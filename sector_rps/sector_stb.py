#!/usr/bin/env python3
"""板块超级顶底 — 东财概念板块指数版

与个股 v2(screen_super_top_bottom_v2.py) 同口径:
  RSV(27) = (CLOSE - LLV(LOW,27)) / (HHV(HIGH,27) - LLV(LOW,27)) * 100
  趋势线   = 3*SMA(RSV,5,1) - 2*SMA(SMA(RSV,5,1),3,1)     (通达信 SMA)
  买入: 趋势线上穿 11 且 量比(最新成交额/前10日均额) >= 1.2 → 评分降序
  卖出: 趋势线下穿 89

数据: 直接读 sector_rps 的板块K线缓存(90.BKxxxx 日K, 含 High/Low)，
不新增任何东财请求；板块池与 RPS 页一致(concept_rps_full.csv)。

输出: sector_rps/data/sector_stb.json + history/sector_stb_<date>_<session>.json
"""

import argparse
import glob
import json
import math
import os
from datetime import datetime, date
from pathlib import Path

import numpy as np
import pandas as pd

SECTOR_DIR = Path(__file__).resolve().parent
DATA_DIR = SECTOR_DIR / "data"
CACHE_DIR = DATA_DIR / "kline_cache"
DEFAULT_CSV = DATA_DIR / "concept_rps_full.csv"
DEFAULT_OUT = DATA_DIR / "sector_stb.json"
HISTORY_DIR = DATA_DIR / "history"

PARAMS = dict(
    n_rsv=27,
    sma1_n=5, sma1_m=1,
    sma2_n=3, sma2_m=1,
    buy_th=11,
    sell_th=89,
    vol_window=10,
    vol_ratio_min=1.2,
)
NEED_BARS = max(PARAMS["n_rsv"], PARAMS["sma1_n"], PARAMS["sma2_n"]) + PARAMS["vol_window"] + 5


def _sma_td(series, n, m):
    """通达信 SMA: Y[i] = (m/n)*X[i] + (1-m/n)*Y[i-1]"""
    x = series.values.astype(np.float64)
    out = np.full(len(x), np.nan)
    alpha = m / n
    first = next((i for i, v in enumerate(x) if np.isfinite(v)), None)
    if first is None:
        return pd.Series(out, index=series.index)
    out[first] = x[first]
    for i in range(first + 1, len(x)):
        if np.isfinite(x[i]):
            prev = out[i - 1] if np.isfinite(out[i - 1]) else x[i]
            out[i] = alpha * x[i] + (1 - alpha) * prev
    return pd.Series(out, index=series.index)


def _calc_trend(df):
    ll = df["low"].rolling(PARAMS["n_rsv"]).min()
    hh = df["high"].rolling(PARAMS["n_rsv"]).max()
    den = (hh - ll).replace(0, np.nan)
    rsv = (df["close"] - ll) / den * 100
    s1 = _sma_td(rsv, PARAMS["sma1_n"], PARAMS["sma1_m"])
    s2 = _sma_td(s1, PARAMS["sma2_n"], PARAMS["sma2_m"])
    return 3 * s1 - 2 * s2


def _score(trend_val, vratio):
    s_trend = max(0.0, 100 * (1 - (trend_val - PARAMS["buy_th"]) / 25))
    s_vol = min(30.0, (vratio - PARAMS["vol_ratio_min"]) * 30)
    return round(s_trend + s_vol, 1)


def _num(v, digits=2):
    try:
        f = float(v)
        return round(f, digits) if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def _read_cache(code, cache_dir):
    path = Path(cache_dir) / f"{code}.csv"
    if not path.exists():
        return None, None
    try:
        df = pd.read_csv(path, encoding="utf-8-sig")
        if not len(df):
            return None, None
        df["date"] = pd.to_datetime(df["date"])
        return df.sort_values("date").reset_index(drop=True), path.stat().st_mtime
    except Exception:
        return None, None


def _detect_session(now=None):
    now = now or datetime.now()
    hhmm = now.strftime("%H:%M")
    return "intraday" if "09:15" <= hhmm < "15:05" else "final"


def compute_board(code, name, cache_dir, ctx):
    df, mtime = _read_cache(code, cache_dir)
    if df is None:
        return None, "no_cache", None
    if "high" not in df.columns or "low" not in df.columns:
        return None, "no_hl", None
    if len(df) < NEED_BARS:
        return None, "short", None
    tail = df.tail(NEED_BARS)
    if not (np.isfinite(tail["high"]).all() and np.isfinite(tail["low"]).all()
            and np.isfinite(tail["close"]).all()):
        return None, "no_hl", None  # 旧缓存行没有 High/Low，等下一轮抓取补齐

    trend = _calc_trend(df)
    tn_raw, tp_raw = trend.iloc[-1], trend.iloc[-2]
    if not np.isfinite(tn_raw) or not np.isfinite(tp_raw):
        return None, "short", None
    tn, tp = float(tn_raw), float(tp_raw)

    close_now = float(df["close"].iloc[-1])
    date_str = df["date"].iloc[-1].strftime("%Y-%m-%d")

    amount_now = float(df["amount"].iloc[-1]) if np.isfinite(df["amount"].iloc[-1]) else None
    vol_avg = df["amount"].iloc[-PARAMS["vol_window"]:-1].mean()
    vratio = (amount_now / vol_avg) if (amount_now and np.isfinite(vol_avg) and vol_avg > 0) else None

    base = {
        "code": code, "name": name, "date": date_str,
        "close": round(close_now, 2),
        "trend": round(tn, 2), "trend_prev": round(tp, 2),
        "v_ratio": round(vratio, 2) if vratio is not None else None,
        **ctx,
    }

    if tp >= PARAMS["sell_th"] and tn < PARAMS["sell_th"]:
        return {**base, "signal": "sell", "signal_note": "趋势线下穿89 → 卖出"}, None, mtime

    if tp <= PARAMS["buy_th"] and tn > PARAMS["buy_th"]:
        if vratio is None or vratio < PARAMS["vol_ratio_min"]:
            return None, "buy_no_vol", mtime
        return {**base, "signal": "buy", "signal_note": "趋势线上穿11 → 买入",
                "score": _score(tn, vratio)}, None, mtime

    return None, None, mtime


def main():
    ap = argparse.ArgumentParser(description="板块超级顶底(东财概念板块)")
    ap.add_argument("--rps-csv", default=str(DEFAULT_CSV))
    ap.add_argument("--cache-dir", default=str(CACHE_DIR))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--history-dir", default=str(HISTORY_DIR))
    ap.add_argument("--session", choices=["auto", "intraday", "final"], default="auto")
    args = ap.parse_args()

    session = _detect_session() if args.session == "auto" else args.session
    print(f"板块超级顶底(东财概念板块)  [{session}]")

    if not os.path.exists(args.rps_csv):
        print(f"❌ 缺少板块清单: {args.rps_csv} (先跑 Step 12 板块RPS)")
        return 2
    boards = pd.read_csv(args.rps_csv, encoding="utf-8-sig")
    print(f"  板块池: {len(boards)} 个 (来自 {os.path.basename(args.rps_csv)})")

    ctx_cols = {
        "rps5": "RPS5", "rps10": "RPS10", "rps20": "RPS20", "rps60": "RPS60",
        "ret20": "ret_20", "mf5": "mf_5", "mf5_pct": "mf_5_pct",
        "money_sig": "money_sig",
    }
    buys, sells = [], []
    stat = {"total": len(boards), "computed": 0, "no_cache": 0,
            "no_hl": 0, "short": 0, "buy_no_vol": 0}
    used_mtimes = []

    for _, row in boards.iterrows():
        code = str(row["code"])
        name = str(row.get("name") or code)
        ctx = {}
        for k, col in ctx_cols.items():
            if col in boards.columns:
                v = row.get(col)
                ctx[k] = v if isinstance(v, str) else _num(v, 2 if k == "mf5" else 1)
            else:
                ctx[k] = None
        res, skip, mtime = compute_board(code, name, args.cache_dir, ctx)
        if skip:
            if skip in stat:
                stat[skip] += 1
            continue
        if mtime:
            used_mtimes.append(mtime)
        if res is None:
            stat["computed"] += 1
            continue
        stat["computed"] += 1
        (buys if res["signal"] == "buy" else sells).append(res)

    buys.sort(key=lambda x: (-x.get("score", 0), x["trend"]))
    sells.sort(key=lambda x: -x["trend"])

    asof = max((b["date"] for b in buys + sells), default=None)
    if asof is None and stat["computed"] == 0:
        # 全部跳过时也给出缓存里的最新日期，方便页面提示
        dates = []
        for path in glob.glob(os.path.join(args.cache_dir, "*.csv")):
            try:
                df = pd.read_csv(path, encoding="utf-8-sig", usecols=["date"])
                if len(df):
                    dates.append(str(df["date"].iloc[-1]))
            except Exception:
                continue
        asof = max(dates) if dates else None
    bar_time = (datetime.fromtimestamp(max(used_mtimes)).strftime("%Y-%m-%d %H:%M")
                if used_mtimes else None)
    intraday = bool(bar_time and asof == date.today().isoformat()
                    and bar_time[11:16] < "15:05")

    payload = {
        "strategy": "sector_super_top_bottom",
        "strategy_name": "板块超级顶底(东财概念板块)",
        "universe": "eastmoney_concept",
        "date": asof,
        "session": session,
        "bar_time": bar_time,
        "intraday": intraday,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "params": PARAMS,
        "coverage": stat,
        "buys": buys,
        "sells": sells,
    }

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    hist_dir = Path(args.history_dir)
    hist_dir.mkdir(parents=True, exist_ok=True)
    hist_path = hist_dir / f"sector_stb_{asof or 'nodata'}_{session}.json"
    hist_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    print(f"  覆盖 {stat['computed']}/{stat['total']} 个板块"
          f"(无缓存 {stat['no_cache']} · 缺High/Low {stat['no_hl']} · 历史不足 {stat['short']}"
          f" · 上穿11但量比不足 {stat['buy_no_vol']})")
    print(f"  数据日期: {asof}  缓存时刻: {bar_time or '—'}")
    print(f"\n🟢 买入信号 {len(buys)} 个板块")
    for b in buys:
        print(f"  {b['code']} {b['name']:<10} 趋势线 {b['trend_prev']}→{b['trend']} "
              f"量比 {b['v_ratio']} 评分 {b.get('score')} 收盘 {b['close']}")
    if not buys:
        print("  无")
    print(f"\n🔴 卖出信号 {len(sells)} 个板块")
    for s in sells[:30]:
        print(f"  {s['code']} {s['name']:<10} 趋势线 {s['trend_prev']}→{s['trend']} 收盘 {s['close']}")
    if not sells:
        print("  无")
    print(f"\n💾 {out}\n💾 {hist_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
