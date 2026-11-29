#!/usr/bin/env python3
"""
RPS趋势策略 V2 — 中长期龙头 (RPS250/RPS120 双硬门槛 + RPS20 只做动能否决)

核心逻辑:
  1. RPS计算: 全市场收益率百分位排名 × 100。
     排名池 = 所有有该窗口历史数据的股票(先算完再过滤)，
     不是"先过市值/量比再排名" —— 否则分位数是在自选子集里自比，数值没有可比性。
  2. 入选条件 (全部满足):
     - RPS_250 >= 80  (中长期龙头主判据)
     - RPS_120 >= 85  (前15%)
     - RPS_20  >= 50  (只否"动能破位"，不再是硬门槛：短期分位与20日涨幅本身同序)
  3. 市值过滤: 总市值 >= 50亿
  4. 流动性过滤: 20日日均成交额 >= 1亿
  5. 放量过滤: 当日成交量 >= 近5日均量 × 1.2
  6. ATR(14) 动态止损 = 收盘价 − 2.0×ATR
  7. 排序: score = RPS250 + RPS120 + 0.3×RPS20 → 输出全部匹配
  8. 附列: 5/20/60日累计涨幅、今日涨幅、今日/5日/10日主力净流入(东财官方日额累加)

数据来源: data_cache_daily/*.csv (Date,Close,High,Low,Open,Volume)
          stock_fundamentals_cache.json (市值)
          strategy/fund_flow.py (push2his 主力净额历史；取不到时只降级为"暂缺"，不拦票)

用法:
    python3 screen_rps_trend_v2.py
    python3 screen_rps_trend_v2.py --top 10        # 只取Top10
    python3 screen_rps_trend_v2.py --no-mcap-filter    # 跳过市值过滤
    python3 screen_rps_trend_v2.py --no-amount-filter  # 跳过成交额过滤
    python3 screen_rps_trend_v2.py --no-flow           # 跳过资金面取数
"""

import os, sys, json, glob, argparse, numpy as np, pandas as pd
from tqdm import tqdm
from datetime import date

# ═══ 可调参数 ═══
PARAMS = dict(
    max_hold_count   = 5,       # 最大持仓数
    min_market_cap   = 50.0,    # 最小市值（亿元）
    min_daily_amount = 1.0,     # 20日日均成交额（亿元）
    rps_long_min     = 80,      # 250日RPS最小值（硬门槛）
    rps_month_min    = 85,      # 120日RPS最小值（硬门槛）
    rps_day_veto     = 50,      # 20日RPS破位线（低于此才剔，不是入选条件）
    w_rps250         = 1.0,     # 评分权重
    w_rps120         = 1.0,
    w_rps20          = 0.3,
    volume_ratio_min = 1.2,     # 5日均量放量倍数
    atr_period       = 14,      # ATR计算周期
    atr_multiplier   = 2.0,     # ATR动态止损倍数
    ret_windows      = (5, 20, 60, 120, 250),
)

_CACHE = {}
_BASE  = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_BASE, "strategy"))

# ═══ 名称 & 基本面 ═══
def _load_names():
    if "names" in _CACHE: return _CACHE["names"]
    _CACHE["names"] = {}
    for p in [_BASE + "/stock_names.json", _BASE + "/../stock_names.json"]:
        if os.path.exists(p):
            try:
                with open(p) as f: _CACHE["names"] = json.load(f); return _CACHE["names"]
            except: pass
    return _CACHE["names"]

def _name(t):
    if "names" not in _CACHE: _load_names()
    return _CACHE["names"].get(t, "")

def _load_fund():
    if "fund" in _CACHE: return _CACHE["fund"]
    _CACHE["fund"] = {}
    fp = _BASE + "/stock_fundamentals_cache.json"
    if os.path.exists(fp):
        try:
            with open(fp) as f: _CACHE["fund"] = json.load(f)
        except: pass
    return _CACHE["fund"]

def _mcap(t):
    if "fund" not in _CACHE: _load_fund()
    return _CACHE["fund"].get(t, {}).get("mcap_yi", None)

# ═══ 指标 ═══
def _atr(df, w=14):
    """计算ATR (Average True Range)"""
    prev = df["Close"].shift(1)
    tr = pd.concat([
        df["High"] - df["Low"],
        (df["High"] - prev).abs(),
        (df["Low"] - prev).abs()
    ], axis=1).max(axis=1)
    return tr.rolling(w).mean()

def _calc_rps(returns_dict):
    """全市场RPS: 百分位排名 × 100"""
    if not returns_dict: return {}
    df_ret = pd.DataFrame(list(returns_dict.items()), columns=["code", "ret"])
    df_ret["rps"] = df_ret["ret"].rank(pct=True) * 100
    return dict(zip(df_ret["code"], df_ret["rps"]))

# ═══ 逐股取数（只算不筛，排名池要覆盖全市场） ═══
def collect_metrics(filepath):
    ticker = os.path.basename(filepath).replace(".csv", "")
    nm = _name(ticker)
    if nm and ('ST' in nm.upper() or '退' in nm):
        return ticker, "ST/退市"

    try:
        df = pd.read_csv(filepath, parse_dates=["Date"])
        df = df.sort_values("Date").reset_index(drop=True)
        for c in ["Close", "High", "Low", "Open", "Volume"]:
            df[c] = pd.to_numeric(df[c], errors="coerce")
        df.dropna(subset=["Close", "High", "Low", "Volume"], inplace=True)
    except:
        return ticker, "read_error"

    if len(df) < max(PARAMS["atr_period"], 5) + 1:
        return ticker, f"bars不足: {len(df)}"

    close_now = float(df["Close"].iloc[-1])
    m = {
        "name":  nm,
        "date":  df["Date"].iloc[-1].strftime("%Y-%m-%d"),
        "close": round(close_now, 2),
        "bars":  len(df),
    }
    # 各窗口累计涨幅：历史不够长的窗口留空，让它在别的窗口里仍参与排名
    for w in PARAMS["ret_windows"]:
        if len(df) > w:
            base = float(df["Close"].iloc[-(w + 1)])
            m[f"ret_{w}"] = round(close_now / base - 1.0, 4) if base > 0 else None

    vol_now   = float(df["Volume"].iloc[-1])
    vol_avg_5 = float(df["Volume"].iloc[-6:-1].mean())
    m["vol_ratio"] = round(vol_now / vol_avg_5, 2) if vol_avg_5 > 0 else 1.0
    m["avg_amount_yi"] = round(float((df["Close"] * df["Volume"]).iloc[-20:].mean()) / 1e8, 2)
    m["mcap_yi"] = _mcap(ticker)

    atr_val = float(_atr(df, PARAMS["atr_period"]).iloc[-1])
    m["atr"] = round(atr_val, 2) if np.isfinite(atr_val) else None
    m["atr_stop_2x"] = round(close_now - PARAMS["atr_multiplier"] * atr_val, 2) \
                       if np.isfinite(atr_val) else None
    return ticker, m

# ═══ 门槛（排名算完之后再施加） ═══
def apply_gates(t, m, rps, args):
    """返回 (是否入选, 淘汰原因)"""
    r250 = rps[250].get(t)
    r120 = rps[120].get(t)
    r20  = rps[20].get(t)
    if r250 is None: return False, "历史不足250日"
    if r250 < PARAMS["rps_long_min"]:  return False, "RPS250不足"
    if r120 is None or r120 < PARAMS["rps_month_min"]: return False, "RPS120不足"

    mc = m.get("mcap_yi")
    if not args.no_mcap_filter:
        if mc is not None and float(mc) < PARAMS["min_market_cap"]:
            return False, "市值不足"
    if not args.no_amount_filter:
        if (m.get("avg_amount_yi") or 0) < PARAMS["min_daily_amount"]:
            return False, "日均成交额不足"
    if m["vol_ratio"] < PARAMS["volume_ratio_min"]:
        return False, "放量不足"
    if r20 is not None and r20 < PARAMS["rps_day_veto"]:
        return False, "RPS20动能破位"

    m["rps_20"]   = round(r20, 1) if r20 is not None else None
    m["rps_120"]  = round(r120, 1)
    m["rps_250"]  = round(r250, 1)
    m["score"]    = round(PARAMS["w_rps250"] * r250
                          + PARAMS["w_rps120"] * r120
                          + PARAMS["w_rps20"] * (r20 or 0), 1)
    return True, ""

# ═══ JSON 输出 ═══
def save_json(buy_list, output_dir):
    today = date.today().strftime("%Y-%m-%d")
    os.makedirs(output_dir, exist_ok=True)

    stocks_out = []
    for ticker, d in buy_list:
        stocks_out.append({
            "ticker":        ticker,
            "name":          d.get("name", "") or _name(ticker),
            "date":          d.get("date"),
            "close":         d.get("close"),
            "rps_20":        d.get("rps_20"),
            "rps_120":       d.get("rps_120"),
            "rps_250":       d.get("rps_250"),
            "score":         d.get("score"),
            "ret_5_pct":     None if d.get("ret_5")  is None else round(d["ret_5"]  * 100, 1),
            "ret_20_pct":    None if d.get("ret_20") is None else round(d["ret_20"] * 100, 1),
            "ret_60_pct":    None if d.get("ret_60") is None else round(d["ret_60"] * 100, 1),
            "ret_120_pct":   None if d.get("ret_120") is None else round(d["ret_120"] * 100, 1),
            "chg_pct":       d.get("chg_pct"),
            "mf_today_yi":   d.get("mf_today_yi"),
            "mf_today_pct":  d.get("mf_today_pct"),
            "mf_5d_yi":      d.get("mf_5d_yi"),
            "mf_10d_yi":     d.get("mf_10d_yi"),
            "flow_date":     d.get("flow_date"),
            "volume_ratio":  d.get("vol_ratio"),
            "atr_14":        d.get("atr"),
            "atr_stop_2x":   d.get("atr_stop_2x"),
            "mcap_yi":       d.get("mcap_yi"),
            "avg_amount_yi": d.get("avg_amount_yi"),
            "bars":          d.get("bars"),
        })

    payload = {
        "strategy":       "screen_rps_trend_v2",
        "strategy_name":  "RPS趋势策略 V2",
        "signal_type":    "buy",
        "screen_date":    today,
        "params":         {k: PARAMS[k] for k in [
            "rps_long_min", "rps_month_min", "rps_day_veto",
            "w_rps250", "w_rps120", "w_rps20", "volume_ratio_min",
            "atr_period", "atr_multiplier", "min_market_cap", "min_daily_amount"]},
        "score_note":     "score = RPS250 + RPS120 + 0.3×RPS20 (自 2026-11-26 起，与更早 JSON 不同量纲)",
        "rps_universe":   {str(w): v for w, v in _universe_size.items()},
        "total_matched":  len(stocks_out),
        "stocks":         stocks_out,
    }

    dated  = os.path.join(output_dir, f"screen_rps_trend_v2_{today}.json")
    latest = os.path.join(output_dir, "screen_rps_trend_v2_latest.json")
    for p in [dated, latest]:
        with open(p, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    print(f"\n💾 JSON 已保存:\n   {dated}\n   {latest}")

_universe_size = {}

# ═══ 主流程 ═══
def main():
    ap = argparse.ArgumentParser(description="RPS中长期龙头 V2 — RPS250≥80 + RPS120≥85 + RPS20破位否决")
    ap.add_argument("--data-dir", default="/Users/skyler/workspace/stock_selection/data_cache_daily")
    ap.add_argument("--output-dir", default="/Users/skyler/workspace/stock_selection/output/strategy")
    ap.add_argument("--top", type=int, default=None, help="只取TopN（默认=不截断）")
    ap.add_argument("--no-mcap-filter", action="store_true", help="跳过市值过滤")
    ap.add_argument("--no-amount-filter", action="store_true", help="跳过日均成交额过滤")
    ap.add_argument("--no-flow", action="store_true", help="跳过主力资金取数")
    ap.add_argument("--rps-long", type=int, default=None, help="RPS250阈值（默认80）")
    ap.add_argument("--rps-month", type=int, default=None, help="RPS120阈值（默认85）")
    ap.add_argument("--rps-day-veto", type=int, default=None, help="RPS20破位线（默认50）")
    args = ap.parse_args()

    if args.rps_long is not None:   PARAMS["rps_long_min"] = args.rps_long
    if args.rps_month is not None:  PARAMS["rps_month_min"] = args.rps_month
    if args.rps_day_veto is not None: PARAMS["rps_day_veto"] = args.rps_day_veto
    N = args.top  # None = 不截断

    print(f"╔{'═'*58}╗")
    print(f"║  📊 RPS中长期龙头 V2 (全市场排名)                   ║")
    print(f"║     RPS250≥{PARAMS['rps_long_min']}  RPS120≥{PARAMS['rps_month_min']}  "
          f"RPS20<{PARAMS['rps_day_veto']}破位剔除                    ║")
    print(f"║     放量≥{PARAMS['volume_ratio_min']:.1f}x  市值≥{PARAMS['min_market_cap']:.0f}亿"
          f"  日均额≥{PARAMS['min_daily_amount']:.0f}亿   {('Top%d' % N) if N else '全部'}        ║")
    print(f"╚{'═'*58}╝\n")

    csvs = sorted(glob.glob(os.path.join(args.data_dir, "*.csv")))
    print(f"📁 共 {len(csvs)} 只股票，开始扫描…\n")

    _load_names(); _load_fund()

    # ── 单趟取数：先拿全市场收益率，再排名，最后才过滤 ──
    metrics, dropped, too_short = {}, {}, 0
    for fp in tqdm(csvs, desc="扫描中"):
        t, m = collect_metrics(fp)
        if isinstance(m, str):
            dropped[m] = dropped.get(m, 0) + 1
            continue
        if 250 in PARAMS["ret_windows"] and "ret_250" not in m:
            too_short += 1
        metrics[t] = m

    ret_maps = {w: {t: m[f"ret_{w}"] for t, m in metrics.items()
                    if m.get(f"ret_{w}") is not None}
                for w in PARAMS["ret_windows"]}
    rps = {w: _calc_rps(v) for w, v in ret_maps.items()}
    _universe_size.clear()
    _universe_size.update({w: len(v) for w, v in ret_maps.items()})

    print(f"\n📈 排名池: " + "  ".join(f"RPS{w}={len(v)}只" for w, v in ret_maps.items()))
    print(f"   历史不足250日(仍参与短窗排名): {too_short} 只")
    print(f"   取数阶段剔除: " + ", ".join(f"{k}{v}" for k, v in dropped.items()))

    # ── 门槛 ──
    reasons, candidates = {}, []
    for t, m in metrics.items():
        ok, why = apply_gates(t, m, rps, args)
        if ok:
            candidates.append((t, m))
        elif why:
            reasons[why] = reasons.get(why, 0) + 1

    print(f"\n📋 入选 {len(candidates)} 只 | 淘汰: "
          + (", ".join(f"{k}{v}" for k, v in sorted(reasons.items(), key=lambda x: -x[1])) or "无"))

    # ── 主力资金 + 今日涨幅 ──
    if candidates and not args.no_flow:
        import fund_flow
        codes = [t for t, _ in candidates]
        flow, why = fund_flow.fetch_flow(codes)
        if not flow:
            print(f"⚠️  主力资金数据不可用({why}) —— 本次资金面列显示「暂缺」，不影响选股结果")
        else:
            partial = False
            for t, d in candidates:
                fd = flow.get(t) or {}
                for k in ("mf_today_yi", "mf_today_pct", "mf_5d_yi", "mf_10d_yi", "chg_pct", "flow_date"):
                    d[k] = fd.get(k)
                partial = partial or fd.get("flow_partial")
            n_miss = sum(1 for _, d in candidates if d.get("mf_today_yi") is None)
            print(f"💰 主力资金: 取到 {len(flow)}/{len(codes)} 只"
                  + (f"，仍缺 {n_miss} 只" if n_miss else "")
                  + ("（当日未收盘，为盘中值）" if partial else ""))
            try:    # 只留档，失败不影响主流程
                snap = fund_flow.fetch_snapshot()
                n = fund_flow.append_log(codes, flow, snap,
                                         candidates[0][1].get("date") or date.today().isoformat())
                print(f"   已留档 {n} 条 → output/fundflow/fund_flow_daily.csv "
                      f"(累计 {fund_flow.log_days()} 个交易日)")
            except Exception as e:
                print(f"   留档失败(不影响选股): {type(e).__name__}: {e}")

    # ── 排序 ──
    candidates.sort(key=lambda x: x[1]["score"], reverse=True)
    if N is not None and len(candidates) > N:
        buy_list = candidates[:N]
        print(f"⚠️  共 {len(candidates)} 只满足条件 → Top{N}\n")
    else:
        buy_list = candidates

    # ── 打印 ──
    print(f"{'='*148}")
    print(f"🟢 买入信号 {len(buy_list)} 只 — 按 Score 降序")
    print(f"{'='*148}")
    hdr = (f"  {'排名':>3}  {'代码':>6}  {'名称':<8}  {'收盘':>7}  "
           f"{'RPS20':>5} {'RPS120':>6} {'RPS250':>6} {'Score':>6}  "
           f"{'量比':>5}  {'5日%':>6} {'20日%':>6} {'60日%':>6}  "
           f"{'今%':>6}  {'主力今':>7} {'5日':>7} {'10日':>7}  {'止损':>7}  {'市值':>6}")
    print(hdr)
    print(f"{'─'*148}")

    def _f(v, w=6, dec=1, na="  暂缺"):
        return f"{v:>{w}.{dec}f}" if isinstance(v, (int, float)) else f"{na:>{w}}"

    for rank, (t, d) in enumerate(buy_list, 1):
        nm = d.get('name', '') or _name(t)
        print(f"  {rank:>3}  {t:>6}  {nm:<8}  {d['close']:>7.2f}  "
              f"{_f(d.get('rps_20'), 5)} {_f(d.get('rps_120'), 6)} {_f(d.get('rps_250'), 6)} "
              f"{_f(d.get('score'), 6)}  "
              f"{_f(d.get('vol_ratio'), 5, 2, '?')}x  "
              f"{_f(None if d.get('ret_5') is None else d['ret_5'] * 100)} "
              f"{_f(None if d.get('ret_20') is None else d['ret_20'] * 100)} "
              f"{_f(None if d.get('ret_60') is None else d['ret_60'] * 100)}  "
              f"{_f(d.get('chg_pct'))}  "
              f"{_f(d.get('mf_today_yi'), 7, 2)} {_f(d.get('mf_5d_yi'), 7, 2)} {_f(d.get('mf_10d_yi'), 7, 2)}  "
              f"{_f(d.get('atr_stop_2x'), 7, 2, 'N/A')}  {_f(d.get('mcap_yi'), 6, 0, '?')}")
    print(f"{'─'*148}")
    print("  说明: 主力单位=亿元(当日/近5日/近10日东财官方日额累加)  2×ATR止损=收盘价−2.0×ATR")
    print("        Score=RPS250+RPS120+0.3×RPS20  |  RPS=全市场同窗口收益分位×100\n")

    if not buy_list:
        print("😐 当前无股票满足全部条件。")

    save_json(buy_list, args.output_dir)

if __name__ == "__main__":
    main()
