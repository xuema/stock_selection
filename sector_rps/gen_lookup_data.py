#!/usr/bin/env python3
"""生成 docs/money_lookup_rps.js —— 全市场个股 + 板块 RPS 截面，供主力资金查询页按需加载。

个股: data_cache_daily/ 的日线收盘价为主。该缓存来自 yfinance 筛选池，缺茅台等未入池股票，
      所以再从东财补齐缺口：clist 拉全市场代码表(约5900只)，对缓存里没有的股票抓 push2his 日线
      (fqt=1 前复权, 与 yfinance 口径一致)，落到 sector_rps/data/stock_kline_gap/ 断点缓存。
      截面统一截止到 asof(缓存里最新一天)，停牌/缺当天的股票不进截面。
      口径与板块页一致: ret_p=(close[-1]-close[-(p+1)])/close[-(p+1)]，RPS=rank(method="min")/valid*100。
板块: 直接取 sector_rps.json 里已算好的 RPS（题材口径 438 个）。
"""
import concurrent.futures as cf
import json
import os
import sys
import time
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
from sector_rps_concept import _get_json, pin_eastmoney_dns  # 复用 DoH 绑定的东财 HTTP 栈

BASE = Path(__file__).resolve().parent.parent
DOCS = Path(os.environ.get("RPS_DOCS_DIR") or BASE / "docs")
CACHE = Path(os.environ.get("LOOKUP_CACHE_DIR") or BASE / "data_cache_daily")
SNAP = Path(os.environ.get("RPS_DATA_DIR") or Path(__file__).parent / "data") / "sector_rps.json"
GAP_DIR = Path(__file__).parent / "data" / "stock_kline_gap"
OUT = DOCS / "money_lookup_rps.js"
PERIODS = [5, 10, 20, 60, 120]

CLIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"
KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
STOCK_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
WORKERS = 8


def load_cache():
    frames, last_dates = {}, []
    for path in CACHE.glob("*.csv"):
        try:
            df = pd.read_csv(path, usecols=["Date", "Close"], encoding="utf-8-sig")
        except Exception:
            continue
        df = df.dropna(subset=["Close", "Date"])
        if df.empty:
            continue
        df["Date"] = df["Date"].astype(str).str.slice(0, 10)
        df = df.drop_duplicates("Date", keep="last").sort_values("Date")
        frames[path.stem] = df
        last_dates.append(df["Date"].iloc[-1])
    asof = max(last_dates) if last_dates else None
    return frames, asof


def stock_universe():
    """全市场 A 股代码表 {code: market(0/1)}，分页拉 clist。"""
    out, page = {}, 1
    while True:
        d = _get_json(CLIST_URL, {"pn": str(page), "pz": "100", "po": "0", "np": "1",
                                  "fltt": "2", "invt": "2", "fid": "f12", "fs": STOCK_FS,
                                  "fields": "f12,f13,f14"})
        data = (d or {}).get("data") or {}
        diff = data.get("diff") or []
        for it in diff:
            code = str(it.get("f12") or "")
            if len(code) == 6 and code.isdigit():
                out[code] = int(it.get("f13") or 0)
        if not diff or page * 100 >= int(data.get("total") or 0):
            break
        page += 1
    return out


def _read_gap_file(code):
    path = GAP_DIR / f"{code}.csv"
    if not path.exists():
        return None
    try:
        df = pd.read_csv(path, dtype={"Date": str})
        return df.dropna(subset=["Close"]).sort_values("Date")
    except Exception:
        return None


def _fetch_gap_klines(jobs):
    """jobs: [(code, market)] → {code: Date/Close df}，多线程抓 push2his。"""
    GAP_DIR.mkdir(parents=True, exist_ok=True)

    def one(job):
        code, mk = job
        d = _get_json(KLINE_URL, {"secid": f"{mk}.{code}", "klt": "101", "fqt": "1",
                                  "lmt": "140", "end": "20500101",
                                  "fields1": "f1", "fields2": "f51,f53"},
                      retries=3, pause=1.0, timeout=8)
        klines = ((d or {}).get("data") or {}).get("klines") or []
        rows = []
        for line in klines:
            parts = line.split(",")
            if len(parts) >= 2:
                try:
                    rows.append((parts[0][:10], float(parts[1])))
                except ValueError:
                    continue
        if len(rows) < 3:
            return code, None
        df = pd.DataFrame(rows, columns=["Date", "Close"])
        df.to_csv(GAP_DIR / f"{code}.csv", index=False)
        return code, df

    out, failed = {}, 0
    with cf.ThreadPoolExecutor(max_workers=WORKERS) as pool:
        for code, df in pool.map(one, jobs):
            if df is None:
                failed += 1
            else:
                out[code] = df
    return out, failed


def fill_gap(frames, asof):
    """把缓存池之外的股票补进来。已对到 asof 的本地缓存文件直接复用，过期才重抓。"""
    universe = stock_universe()
    if not universe:
        print("  ⚠️ 拿不到全市场代码表，本次只用缓存池")
        return 0, 0
    gap = [(c, mk) for c, mk in universe.items() if c not in frames]
    reused = skipped = 0
    todo = []
    for code, mk in gap:
        df = _read_gap_file(code)
        if df is not None and not df.empty and str(df["Date"].iloc[-1])[:10] == asof:
            frames[code] = df[df["Date"] <= asof].reset_index(drop=True)
            reused += 1
        else:
            todo.append((code, mk))
    fetched, failed = _fetch_gap_klines(todo) if todo else ({}, 0)
    for code, df in fetched.items():
        df = df[df["Date"] <= asof]
        if not df.empty and str(df["Date"].iloc[-1])[:10] == asof:
            frames[code] = df.reset_index(drop=True)
        else:
            skipped += 1
    print(f"  缺口 {len(gap)} 只: 本地复用 {reused} / 新抓成功 {len(fetched)-skipped} / "
          f"抓取失败 {failed} / 未对到 {asof} 剔除 {skipped}")
    return reused + len(fetched) - skipped, len(gap)


def stock_rps(frames, asof):
    rows = {}
    for code, df in frames.items():
        if str(df["Date"].iloc[-1])[:10] != asof:
            continue  # 停牌/缺最新一根，不参与当天截面
        close = df["Close"].astype(float)
        row = {}
        for p in PERIODS:
            row[p] = (close.iloc[-1] / close.iloc[-1 - p] - 1) * 100 if len(close) >= p + 1 else None
        rows[code] = row
    df = pd.DataFrame.from_dict(rows, orient="index")
    out = {}
    for p in PERIODS:
        col = df[p]
        valid = col.notna().sum()
        rank = col.rank(method="min", ascending=True)
        df[f"r{p}"] = (rank / valid * 100).round(1) if valid else None
    for code in df.index:
        out[code] = [None if pd.isna(df.at[code, f"r{p}"]) else float(df.at[code, f"r{p}"])
                     for p in PERIODS]
    return out


def board_rps():
    try:
        snap = json.loads(SNAP.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"  ⚠️ 读不到板块快照 {SNAP}: {exc}")
        return {}, None
    out = {}
    for s in snap.get("sectors", []):
        vals = [s.get(f"RPS{p}") for p in PERIODS]
        if any(v is not None for v in vals):
            out[s["code"]] = vals
    return out, snap.get("date")


def main():
    t0 = time.time()
    pin_eastmoney_dns()
    frames, asof = load_cache()
    if not frames or asof is None:
        print(f"  ❌ 日线缓存为空({CACHE})，放弃生成")
        return 1
    fill_gap(frames, asof)
    stocks = stock_rps(frames, asof)
    boards, board_date = board_rps()
    payload = {
        "asof": asof,
        "board_date": board_date,
        "built_at": time.strftime("%Y-%m-%d %H:%M"),
        "periods": PERIODS,
        "stocks": stocks,
        "boards": boards,
    }
    body = "window.LOOKUP_RPS=" + json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + ";"
    DOCS.mkdir(parents=True, exist_ok=True)
    OUT.write_text(body, encoding="utf-8")
    print(f"  ✅ {OUT} ({len(body)/1024:.0f} KB) 个股 {len(stocks)} 只 / 板块 {len(boards)} 个，"
          f"个股日线截至 {asof}，板块RPS截至 {board_date}，用时 {time.time()-t0:.0f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
