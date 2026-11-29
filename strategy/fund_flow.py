#!/usr/bin/env python3
"""
个股主力资金层 —— 给 strategy/ 下的选股脚本共用。

主口径来源: push2his fflow/daykline (个股每日主力净额与净占比历史)。
  东财 5日/10日 排行榜本身就是"最近 N 个交易日官方日额求和"，所以这里按同样方式累加，
  口径与官方一致，不是本地拼凑的近似值。

字段布局 (fields2=f51..f65，2026-11-26 用 000027 逐列核过，四档净额严格加总为 0，
占比列符号与金额列一致，且 主力净占比 = 大单占比 + 超大单占比):
  0 日期 | 1 主力净额 | 2 小单净额 | 3 中单净额 | 4 大单净额 | 5 超大单净额
  6 主力净占比 | 7 小单占比 | 8 中单占比 | 9 大单占比 | 10 超大单占比
  11 收盘价 | 12 涨跌幅
净占比的分母是当日总成交额，不是主力自身吞吐量 —— 别用 datacenter 的四档加减自己算。

连通性现状 (2026-11-26):
  - 系统代理 (127.0.0.1:63513) 不转发东财域名，老实读环境变量的库一律 ProxyError，
    所以这里所有请求都 trust_env=False 直连。
  - 本机 DNS 把东财域名解析进 198.18.0.0/15 (fake-IP 段)，直连会被 RST，
    所以要先用 DoH 拿真 IP 再逐个节点实测。
  - 节点健康会轮动：同一时刻有节点 200、有节点 502/拒连，因此必须轮询而不是写死 IP。
  - push2 (实时 clist 排行榜，含现成的 f164/f174) 长期不可用，push2his 多数时候可用。

辅助来源: datacenter-web RPT_DMSK_TS_STOCKNEW —— 一次翻页拿全市场当日主力净额与
20/60日主力成本，用于全市场横向对比和留档，不用于出净占比(分母口径不同)。
"""

import os
import csv
import socket
import threading
import time
from datetime import date, datetime

import requests

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOG_DIR = os.path.join(BASE, "output", "fundflow")
LOG_FILE = os.path.join(LOG_DIR, "fund_flow_daily.csv")

UT = "b2884a393a59ad64002292a3e90d46a5"
HOST_HIS = "push2his.eastmoney.com"
FFLOW_URL = f"https://{HOST_HIS}/api/qt/stock/fflow/daykline/get"
HOST_RT = "push2.eastmoney.com"
RT_URL = f"https://{HOST_RT}/api/qt/ulist.np/get"
RT_FIELDS = "f12,f14,f3,f62,f184,f164,f165,f174,f175,f124,f116,f117"
DC_URL = "https://datacenter-web.eastmoney.com/api/data/v1/get"
DC_REPORT = "RPT_DMSK_TS_STOCKNEW"
DC_COLUMNS = ("SECURITY_CODE,SECURITY_NAME_ABBR,CLOSE_PRICE,CHANGE_RATE,PRIME_INFLOW,"
              "PRIME_COST_20DAYS,PRIME_COST_60DAYS,ORG_PARTICIPATE,TURNOVERRATE")
DOH_RESOLVERS = ("https://223.5.5.5/resolve", "https://dns.google/resolve")
# 2026-11-26 实测出现过的节点，作为 DoH 全挂时的兜底候选
STATIC_IPS = {HOST_HIS: ["101.226.30.221", "120.79.191.232", "119.3.232.150",
                         "117.184.38.143", "61.129.129.199"]}

IDX_DATE, IDX_PRIME = 0, 1
IDX_MAIN_PCT = 6
IDX_CLOSE, IDX_CHG = 11, 12

_lock = threading.Lock()
_node_cache = {}


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f


def _direct_sess():
    s = requests.Session()
    s.trust_env = False          # 走系统代理会被拒；必须直连
    s.headers.update({"User-Agent": "Mozilla/5.0"})
    return s


# ──────────────── 节点解析与轮询 ────────────────
def _doh_ips(host):
    out = []
    for resolver in DOH_RESOLVERS:
        try:
            ans = (_direct_sess().get(resolver, params={"name": host, "type": "A"},
                                      timeout=5,
                                      headers={"Accept": "application/dns-json"}
                                      ).json() or {}).get("Answer") or []
        except Exception:
            continue
        for a in ans:
            v = str(a.get("data", ""))
            if a.get("type") == 1 and v.split(".")[0].isdigit() and v not in out:
                out.append(v)
    return out


def node_pool(host):
    with _lock:
        if host in _node_cache:
            return _node_cache[host]
    pool = []
    for ip in _doh_ips(host) + STATIC_IPS.get(host, []):
        if ip not in pool:
            pool.append(ip)
    with _lock:
        _node_cache[host] = pool
    return pool


class FlowUnavailable(RuntimeError):
    pass


def _get_json_pinned(url, params, host, tries=6, timeout=5):
    """在候选节点里轮询，直到某个节点给出可用 JSON。"""
    pool = node_pool(host)
    if not pool:
        raise FlowUnavailable("DoH 未解析到节点")
    errs = []
    for ip in pool[:tries]:
        s = _direct_sess()
        saved = socket.getaddrinfo

        def patched(h, *a, **k):
            return saved(ip if h == host else h, *a, **k)

        socket.getaddrinfo = patched
        try:
            r = s.get(url, params=params, timeout=timeout)
            if r.status_code == 200:
                js = r.json()
                if js:
                    with _lock:
                        _node_cache[host] = [ip] + [x for x in pool if x != ip]
                    return js
                errs.append(f"{ip}:空响应")
            else:
                errs.append(f"{ip}:{r.status_code}")
        except Exception as e:
            errs.append(f"{ip}:{type(e).__name__}")
        finally:
            socket.getaddrinfo = saved
    raise FlowUnavailable(" ".join(errs[-4:]))


# ──────────────── 主力净额历史：日额 + 官方窗口累加 ────────────────
def fetch_stock_flow(code, lmt=12, timeout=5):
    """单只票最近 lmt 个交易日的日额序列。返回 dict 或 None。"""
    params = {"lmt": str(lmt), "klt": "101", "secid": f"{_market(code)}.{code}",
              "fields1": "f1,f2,f3,f7",
              "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61,f62,f63,f64,f65",
              "ut": UT}
    try:
        js = _get_json_pinned(FFLOW_URL, params, HOST_HIS, timeout=timeout)
    except FlowUnavailable:
        return None
    lines = ((js or {}).get("data") or {}).get("klines") or []
    days = []
    for ln in lines:
        f = ln.split(",")
        if len(f) <= IDX_MAIN_PCT:
            continue
        days.append({"date": f[IDX_DATE],
                     "prime_yi": (_num(f[IDX_PRIME]) or 0) / 1e8,
                     "main_pct": _num(f[IDX_MAIN_PCT]),
                     "close": _num(f[IDX_CLOSE]),
                     "chg_pct": _num(f[IDX_CHG])})
    if not days:
        return None
    return days


def _market(code):
    """东财 secid 市场前缀：沪市 1，深市/北交所 0"""
    return "1" if code[:1] in ("6", "5", "9") else "0"


def _in_session():
    """工作日连续竞价时段(9:30-15:00)。此时日线资金流还没有当天行, 当天数字要用实时口径。"""
    n = datetime.now()
    return n.weekday() < 5 and 9 * 60 + 30 <= n.hour * 60 + n.minute < 15 * 60


def fetch_flow_realtime(codes, chunk=60):
    """
    盘中实时主力资金(clist 口径): f62 当日净额(元) / f184 净占比(×100)
    / f164 5日净额 / f165 5日净占比 / f174 10日净额 / f175 10日净占比
    / f3 涨跌幅(×100)。含当天未收盘值。
    """
    out = {}
    for i in range(0, len(codes), chunk):
        part = codes[i:i + chunk]
        secids = ",".join(f"{_market(c)}.{c}" for c in part)
        try:
            js = _get_json_pinned(RT_URL, {"secids": secids, "ut": UT, "fields": RT_FIELDS},
                                  HOST_RT, tries=6, timeout=6)
        except FlowUnavailable:
            continue
        for d in ((js or {}).get("data") or {}).get("diff") or []:
            c = str(d.get("f12") or "")
            v = _num(d.get("f62"))
            if len(c) != 6 or v is None:
                continue
            ts = _num(d.get("f124"))
            # 行情时间戳不是今天就说明market没开(节假日/停牌), 返回值是上一交易日的, 不能用
            if not ts or datetime.fromtimestamp(ts).date() != date.today():
                continue
            pct, d5, d10, chg = (_num(d.get("f184")), _num(d.get("f164")),
                                 _num(d.get("f174")), _num(d.get("f3")))
            p5, p10 = _num(d.get("f165")), _num(d.get("f175"))
            tot_cap, float_cap = _num(d.get("f116")), _num(d.get("f117"))
            out[c] = {
                "mf_today_yi": round(v / 1e8, 4),
                "mf_today_pct": None if pct is None else round(pct / 100, 2),
                "mf_5d_yi": None if d5 is None else round(d5 / 1e8, 4),
                "mf_5d_pct": None if p5 is None else round(p5 / 100, 2),
                "mf_10d_yi": None if d10 is None else round(d10 / 1e8, 4),
                "mf_10d_pct": None if p10 is None else round(p10 / 100, 2),
                "chg_pct": None if chg is None else round(chg / 100, 2),
                "mcap_yi": None if not tot_cap else round(tot_cap / 1e8, 2),
                "float_mcap_yi": None if not float_cap else round(float_cap / 1e8, 2),
                "flow_date": date.today().isoformat(),
            }
    return out


def _window_flow(days, n):
    """最近 n 个交易日: (主力净额合计亿, 净占比%)。
    净占比 = 净额合计 / 成交额合计; 成交额用 日净额/(日净占比/100) 反推
    (日占比=净额/成交额, 与官方同口径, 不需要额外拉成交额)。"""
    w = days[-n:]
    net = sum(d["prime_yi"] for d in w)
    amt = sum(d["prime_yi"] / (d["main_pct"] / 100.0)
              for d in w if d["main_pct"] and d["prime_yi"])
    return round(net, 4), (round(net / amt * 100, 2) if amt else None)


def fetch_flow(codes, lmt=25, pause=0.05):
    """
    批量取候选票资金面。返回 ({code: {...}}, reason)。
      mf_today_yi   当日主力净流入净额(亿)
      mf_today_pct  当日主力净流入净占比(%)  —— 东财官方口径
      mf_5d_yi      最近5个交易日日额累加     —— 与东财 5 日排行榜同口径
      mf_5d_pct     最近5日净占比(%)         —— 官方 5 日占比(实时)或同口径累加
      mf_10d_yi     最近10个交易日日额累加
      mf_10d_pct    最近10日净占比(%)
      mf_20d_yi     最近20个交易日日额累加
      mf_20d_pct    最近20日净占比(%)        —— 东财无官方20日字段, 按同口径累加
      mf_5d_prev_yi 截至上一交易日收盘的5日累加(剔掉未收盘的今天)
      chg_pct       当日涨跌幅(%)，与资金数据同一交易日
      flow_partial  最新一行是否还没收盘
    盘中(工作日 9:30-15:00)当天/5日/10日改用实时接口, 日线还没有当天行;
    收盘后走日线官方值, 日线尚未落当天行时用实时终值兜底(以 f124 时间戳为准)。
    """
    out = {}
    today = date.today().isoformat()
    closed_now = datetime.now().hour >= 15
    rt = fetch_flow_realtime(codes) if (_in_session() or closed_now) else {}
    errs = 0
    for c in codes:
        days = fetch_stock_flow(c, lmt=lmt)
        if not days:
            r = rt.get(c)
            if not r:
                errs += 1
                continue
            out[c] = {**r, "mf_20d_yi": None, "mf_20d_pct": None,
                      "mf_5d_prev_yi": None, "flow_days": 0, "flow_partial": True}
            continue
        n5, p5 = _window_flow(days, 5)
        n10, p10 = _window_flow(days, 10)
        n20, p20 = _window_flow(days, 20)
        tail = [d for d in days if d["date"] != today]        # 只用已收盘的交易日
        n5_prev = sum(d["prime_yi"] for d in tail[-5:])
        last = days[-1]
        row = {
            "mf_today_yi": round(last["prime_yi"], 4),
            "mf_today_pct": last["main_pct"],
            "mf_5d_yi": n5,
            "mf_5d_pct": p5,
            "mf_10d_yi": n10,
            "mf_10d_pct": p10,
            "mf_20d_yi": n20,
            "mf_20d_pct": p20,
            "mf_5d_prev_yi": round(n5_prev, 4),
            "chg_pct": last["chg_pct"],
            "mcap_yi": None,
            "flow_date": last["date"],
            "flow_days": len(days),
            "flow_partial": (last["date"] == today and not closed_now),
        }
        r = rt.get(c)
        if r:                      # 盘中: 日线最后一行是昨收, 当天数字用实时值覆盖
            for k in ("mf_today_yi", "mf_today_pct", "mf_5d_yi", "mf_5d_pct",
                      "mf_10d_yi", "mf_10d_pct", "chg_pct", "mcap_yi"):
                if r.get(k) is not None:
                    row[k] = r[k]
            row["flow_date"] = r["flow_date"]
            row["flow_partial"] = not closed_now
        out[c] = row
        if pause:
            time.sleep(pause)
    if not out:
        return {}, f"push2his 主力净额历史取不到（{errs} 只全失败，节点轮询无可用）"
    if errs:
        return out, f"{errs} 只未取到"
    return out, ""


# ──────────────── 全市场当日快照（含 20/60 日主力成本） ────────────────
def fetch_snapshot(pages=12, page_size=500, timeout=10):
    """一次翻页拿全市场当日主力净额与主力成本；失败返回 {}，绝不让主流程挂掉。"""
    out, s = {}, _direct_sess()
    for page in range(1, pages + 1):
        params = {"reportName": DC_REPORT, "columns": DC_COLUMNS,
                  "pageSize": str(page_size), "pageNumber": str(page),
                  "source": "WEB", "client": "WEB",
                  "sortColumns": "SECURITY_CODE", "sortTypes": "1"}
        try:
            r = s.get(DC_URL, params=params, timeout=timeout)
            if r.status_code != 200:
                break
            payload = r.json()
        except Exception:
            break
        items = ((payload or {}).get("result") or {}).get("data") or []
        if not items:
            break
        for it in items:
            code = str(it.get("SECURITY_CODE") or "").zfill(6)
            if len(code) != 6:
                continue
            close = _num(it.get("CLOSE_PRICE"))
            c20, c60 = _num(it.get("PRIME_COST_20DAYS")), _num(it.get("PRIME_COST_60DAYS"))
            prime = _num(it.get("PRIME_INFLOW"))
            out[code] = {
                "code": code,
                "name": it.get("SECURITY_NAME_ABBR"),
                "snap_mf_yi": None if prime is None else round(prime / 1e8, 3),
                "close": close,
                "chg_pct": _num(it.get("CHANGE_RATE")),
                "cost_dev_20_pct": None if not close or not c20 else round((close / c20 - 1) * 100, 2),
                "cost_dev_60_pct": None if not close or not c60 else round((close / c60 - 1) * 100, 2),
                "org_participate": _num(it.get("ORG_PARTICIPATE")),
                "turnover_pct": _num(it.get("TURNOVERRATE")),
            }
        total = ((payload or {}).get("result") or {}).get("count") or 0
        if page * page_size >= total:
            break
    return out


# ──────────────── 每日留档 ────────────────
LOG_FIELDS = ["code", "mf_today_yi", "mf_today_pct", "mf_5d_yi", "mf_10d_yi",
              "cost_dev_20_pct", "cost_dev_60_pct", "org_participate"]


def append_log(codes, flow, snapshot, trade_date):
    """按日 upsert 候选票的资金面；同一交易日重复运行只覆盖不重复累加。"""
    if not trade_date or not flow:
        return 0
    os.makedirs(LOG_DIR, exist_ok=True)
    keep = {}
    if os.path.exists(LOG_FILE):
        with open(LOG_FILE, newline="", encoding="utf-8") as f:
            for r in csv.DictReader(f):
                if r.get("trade_date") != trade_date:
                    keep[(r.get("trade_date"), r.get("code"))] = r
    rows = list(keep.values())
    added = 0
    for c in codes:
        d = flow.get(c)
        if not d:
            continue
        snap = snapshot.get(c) or {}
        row = {"trade_date": trade_date,
               "captured_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
               "code": c}
        for k in LOG_FIELDS:
            v = d.get(k, snap.get(k))
            row[k] = "" if v is None else v
        rows.append(row)
        added += 1
    rows.sort(key=lambda r: (r.get("trade_date") or "", r.get("code") or ""))
    tmp = LOG_FILE + ".tmp"
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["trade_date", "captured_at", "code"] + LOG_FIELDS[1:])
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, LOG_FILE)
    return added


def log_days():
    if not os.path.exists(LOG_FILE):
        return 0
    with open(LOG_FILE, newline="", encoding="utf-8") as f:
        return len({r["trade_date"] for r in csv.DictReader(f)})


if __name__ == "__main__":
    demo = ["000027", "600519", "300750", "002196"]
    fl, why = fetch_flow(demo)
    for c in demo:
        d = fl.get(c)
        print(f"{c}: " + (f"今{d['mf_today_yi']:+.3f}亿/{d['mf_today_pct']:+.2f}% "
                          f"5日{d['mf_5d_yi']:+.3f} 10日{d['mf_10d_yi']:+.3f} "
                          f"({d['flow_date']}, {d['flow_days']}天)"
                          if d else f"暂缺 {why}"))
    snap = fetch_snapshot()
    print(f"全市场快照: {len(snap)} 只  已留档交易日: {log_days()}")
