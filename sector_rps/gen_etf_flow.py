#!/usr/bin/env python3
"""指数 ETF 份额·规模快照 (docs/etf_flow.json)

按跟踪指数分组，每组取当日成交额最大的 ETF 作为代表（货币/主动等无跟踪指数的
ETF 归为「其他」兜底组）。份额来自交易所官方披露（上交所按日查询、深交所基金
规模报表），规模 = 份额 × 单位净值（东财基金筛选器隐含净值，与交易所净值一致）。
日/周/月变化 = 最新披露日 vs 1/5/20 个交易日前。

历史落在 data/history/etf_flow_history.json 逐日累积（只存代表 ETF；--backfill
可一次性回填近 25 个交易日的份额+净值历史）。页面 docs/etf_flow.html 打开即读
快照，手动刷新。
"""
import argparse
import io
import json
import os
import random
import shutil
import socket
import subprocess
import sys
import time
import warnings
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

import requests

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

DATA_DIR = Path(os.environ.get("RPS_DATA_DIR") or HERE / "data")
DOCS_DIR = Path(os.environ.get("RPS_DOCS_DIR") or HERE.parent / "docs")
HIST_FILE = DATA_DIR / "history" / "etf_flow_history.json"

KEEP_DATES = 30   # 保留最近 30 个披露日（够 20 交易日回看 + 余量）
DELTA_K = (1, 5, 20)
REQ_GAP = (0.4, 0.8)          # 交易所接口请求间隔
LSJZ_GAP = (0.25, 0.55)         # 天天基金净值历史请求间隔
HEAL_CAP = 60
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

FS_URL = "https://datacenter.eastmoney.com/stock/fundselector/api/data/get"
FS_STY = ("SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,DERIVE_INDEX_CODE,INDEX_CODE,"
          "INDEX_NAME,NEW_PRICE,CHANGE_RATE,DEAL_AMOUNT,VOLUME,DEC_TOTALSHARE,DEC_NAV,ETF_TYPE_CODE")
SSE_URL = "https://query.sse.com.cn/commonQuery.do"
SSE_SQL = "COMMON_SSE_ZQPZ_ETFZL_XXPL_ETFGM_SEARCH_L"
SZSE_DATA = "https://fund.szse.cn/api/report/ShowReport/data"
SZSE_XLSX = "https://fund.szse.cn/api/report/ShowReport"
SZSE_HDR = {"Referer": "https://fund.szse.cn/marketdata/etf/index.html",
            "X-Requested-With": "XMLHttpRequest"}
LSJZ_URL = "https://api.fund.eastmoney.com/f10/lsjz"

OTHER_GROUP_LABELS = {"005": "货币ETF（无跟踪指数）", "101": "主动ETF（无跟踪指数）"}


class _Pacer:
    def __init__(self, cap=None):
        self.used = 0
        self.cap = cap

    def take(self):
        if self.cap is not None and self.used >= self.cap:
            return False
        self.used += 1
        return True


def _sleep(gap):
    time.sleep(random.uniform(*gap))


DIRECT_HOSTS = ("query.sse.com.cn", "api.fund.eastmoney.com", "datacenter.eastmoney.com")


def _one_get(url, params, headers, timeout, direct):
    if direct:
        # 绕过本机代理直连（实测更快更稳）；强制 IPv4，避免 IPv6 地址 TLS 握手卡死
        from urllib3.util import connection as u3conn
        orig_fam = u3conn.allowed_gai_family
        u3conn.allowed_gai_family = lambda: socket.AF_INET
        s = requests.Session()
        s.trust_env = False
        try:
            return s.get(url, params=params, headers=headers, timeout=(min(8, timeout), timeout))
        finally:
            s.close()
            u3conn.allowed_gai_family = orig_fam
    return requests.get(url, params=params, headers=headers, timeout=(min(8, timeout), timeout))


def _get(url, params=None, headers=None, timeout=15, retries=3, pause=1.5):
    h = {"User-Agent": UA}
    if headers:
        h.update(headers)
    host = url.split("/")[2]
    modes = (True, False) if host in DIRECT_HOSTS else (False,)
    last = None
    for i in range(retries):
        for direct in modes:
            try:
                r = _one_get(url, params, h, timeout, direct)
                if r.status_code == 200:
                    return r
                last = f"HTTP {r.status_code}"
            except Exception as exc:
                last = f"{exc.__class__.__name__}: {exc}"
        if i < retries - 1:
            time.sleep(pause * (i + 1))
    raise RuntimeError(f"请求失败 {url.split('?')[0]} ({last})")


def _num(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


# ─── 数据源 ────────────────────────────────────────────────────────────────

def fetch_fundselector():
    """东财基金筛选器：全市场 ETF 列表 + 跟踪指数 + 成交额/涨跌幅 + 最新份额/规模。"""
    rows, page = [], 1
    while page <= 5:
        params = {
            "type": "RPTA_APP_FUNDSELECT", "sty": FS_STY,
            "filter": '(ETF_TYPE_CODE="ALL")', "p": str(page), "ps": "2500",
            "sr": "-1", "st": "DEAL_AMOUNT", "source": "FUND_SELECTOR", "client": "APP",
        }
        r = _get(FS_URL, params, {"Referer": "https://fund.eastmoney.com/"})
        js = r.json()
        res = js.get("result") or {}
        data = res.get("data") or []
        rows.extend(data)
        if not res.get("nextpage") or not data:
            break
        page += 1
    if not rows:
        raise RuntimeError("fundselector 返回为空")
    return rows


def _curl_json(url, params, headers, timeout):
    """用系统 curl 直连取 JSON（上交所接口对 Python TLS 指纹偶发挂起，curl 稳定）。"""
    exe = shutil.which("curl")
    if not exe:
        raise RuntimeError("curl 不可用")
    cmd = [exe, "-sS", "--noproxy", "*", "-m", str(timeout), "-H", f"User-Agent: {UA}"]
    for k, v in (headers or {}).items():
        cmd += ["-H", f"{k}: {v}"]
    cmd.append(url + "?" + urlencode(params))
    p = subprocess.run(cmd, capture_output=True, timeout=timeout + 10)
    if p.returncode != 0 or not p.stdout:
        raise RuntimeError(f"curl 失败 rc={p.returncode} {p.stderr.decode('utf-8', 'ignore')[:100]}")
    return json.loads(p.stdout.decode("utf-8", "replace"))


def fetch_sse_shares(stat_date=None):
    """上交所 ETF 规模（某一披露日的全部沪市 ETF）。返回 (日期, {代码: 亿份})。"""
    params = {
        "isPagination": "true", "pageHelp.pageSize": "2000", "pageHelp.pageNo": "1",
        "pageHelp.beginPage": "1", "pageHelp.cacheSize": "1", "pageHelp.endPage": "1",
        "sqlId": SSE_SQL,
    }
    if stat_date:
        params["STAT_DATE"] = stat_date
    js = None
    last = None
    for _ in range(2):
        try:
            js = _curl_json(SSE_URL, params, {"Referer": "https://www.sse.com.cn/"}, 30)
            break
        except Exception as exc:
            last = exc
            time.sleep(1.5)
    if js is None:
        try:
            r = _get(SSE_URL, params, {"Referer": "https://www.sse.com.cn/"}, timeout=20, retries=1, pause=1.0)
            js = r.json()
        except Exception as exc:
            raise RuntimeError(f"SSE 请求失败 ({last}; {exc})")
    rows = js.get("result") or (js.get("pageHelp") or {}).get("data") or []
    out, date = {}, None
    for x in rows:
        code = str(x.get("SEC_CODE") or "")
        vol = _num(x.get("TOT_VOL"))
        if not code or vol is None:
            continue
        date = date or str(x.get("STAT_DATE") or "")[:10]
        out[code] = round(vol / 1e4, 6)   # 万份 → 亿份
    if not out:
        raise RuntimeError(f"SSE 无数据 ({stat_date or 'latest'})")
    return date, out


_SZSE_IPS = []
_SZSE_GOOD = None


def _szse_ips(refresh=False):
    """解析 fund.szse.cn 真实 A 记录（多 DoH 汇总；绕过本机 fake-IP 分流，直连常被断流）。"""
    global _SZSE_IPS
    if _SZSE_IPS and not refresh:
        return list(_SZSE_IPS)
    ips = []
    for u in ("https://dns.alidns.com/resolve?name=fund.szse.cn&type=A",
              "https://doh.pub/dns-query?name=fund.szse.cn&type=A",
              "https://cloudflare-dns.com/dns-query?name=fund.szse.cn&type=A"):
        for direct in (True, False):
            try:
                r = _one_get(u, None, {"Accept": "application/dns-json"}, 8, direct)
                if r.status_code != 200:
                    continue
                got = False
                for a in (r.json().get("Answer") or []):
                    ip = str(a.get("data") or "")
                    if a.get("type") == 1 and ip and ip not in ips:
                        ips.append(ip)
                        got = True
                if got:
                    break
            except Exception:
                continue
    if ips:
        _SZSE_IPS = ips
    return list(ips) or list(_SZSE_IPS)


def _szse_get(url, params, headers, timeout=20):
    """深交所接口：优先解析真实 IP 后 curl 直连（粘住可用 IP，失败再轮换），最后走常规 _get。"""
    global _SZSE_GOOD
    exe = shutil.which("curl")
    full = url + ("?" + urlencode(params) if params else "")
    qh = {"User-Agent": UA}
    qh.update(headers or {})
    last = None
    if exe:
        for attempt in range(2):
            ips = _szse_ips(refresh=(attempt == 1))
            if _SZSE_GOOD in ips:
                ips = [_SZSE_GOOD] + [x for x in ips if x != _SZSE_GOOD]
            for ip in ips:
                cmd = [exe, "-sS", "--noproxy", "*", "--resolve", f"fund.szse.cn:443:{ip}",
                       "-m", str(timeout)]
                for k, v in qh.items():
                    cmd += ["-H", f"{k}: {v}"]
                cmd.append(full)
                try:
                    p = subprocess.run(cmd, capture_output=True, timeout=timeout + 8)
                except Exception as exc:
                    last = exc.__class__.__name__
                    continue
                if p.returncode == 0 and p.stdout:
                    _SZSE_GOOD = ip
                    return p.stdout
                last = f"rc={p.returncode} {p.stderr.decode('utf-8', 'ignore')[:80]}"
            if ips:
                _SZSE_GOOD = None
    try:
        r = _get(url, params, headers, timeout=timeout, retries=3, pause=0.8)
        return r.content
    except Exception as exc:
        raise RuntimeError(f"SZSE 请求失败 ({last}; {exc})")


def _szse_report(catalogid, params, timeout=15):
    q = {"SHOWTYPE": "JSON", "CATALOGID": catalogid, "TABKEY": "tab1",
         "random": f"{random.random():.6f}"}
    q.update(params)
    raw = _szse_get(SZSE_DATA, q, SZSE_HDR, timeout=timeout)
    js = json.loads(raw.decode("utf-8", "replace"))
    block = js[0] if isinstance(js, list) and js else {}
    return block.get("data") or [], block.get("metadata") or {}


def fetch_szse_jjm(code, start=None, end=None, max_pages=6):
    """深交所单只基金份额历史。返回 {日期: 亿份}。"""
    out, page = {}, 1
    while page <= max_pages:
        p = {"loading": "first", "txtDm": code, "PAGENO": str(page)}
        if start:
            p["txtStart"] = start
        if end:
            p["txtEnd"] = end
        rows, meta = _szse_report("fund_jjgm", p)
        if not rows:
            break
        for x in rows:
            d = str(x.get("size_date") or "")[:10]
            v = _num(x.get("current_size"))
            if d and v is not None:
                out[d] = round(v / 1e4, 6)   # 万份 → 亿份
        try:
            pc = int(meta.get("pagecount") or 1)
        except (TypeError, ValueError):
            pc = 1
        if page >= pc:
            break
        page += 1
        _sleep((0.3, 0.55))
    return out


def fetch_szse_list():
    """深交所基金列表（最新快照，含全部深市 ETF 的当前份额）。返回 {代码: 亿份}。"""
    import openpyxl
    content = _szse_get(SZSE_XLSX, {"SHOWTYPE": "xlsx", "CATALOGID": "1000_lf", "TABKEY": "tab1",
                                    "random": f"{random.random():.6f}"},
                        {"Referer": "https://fund.szse.cn/marketdata/fundslist/index.html"}, timeout=30)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
    ws = wb[wb.sheetnames[0]]
    it = ws.iter_rows(values_only=True)
    header = [str(x or "").strip() for x in next(it)]
    idx = {k: i for i, k in enumerate(header)}
    out = {}
    for row in it:
        code = str(row[idx.get("基金代码", 0)] or "").strip()
        cat = str(row[idx.get("基金类别", 2)] or "").strip()
        if not code or cat != "ETF":
            continue
        share = _num(row[idx.get("当前规模(份)", 5)])
        if share is None:
            continue
        out[code] = round(share / 1e8, 6)   # 份 → 亿份
    if not out:
        raise RuntimeError("SZSE 基金列表为空")
    return out


def fetch_lsjz(code, pages=2):
    """天天基金单只基金单位净值历史。返回 {日期: 净值}（接口每页最多 20 条，翻 pages 页）。"""
    out = {}
    for page in range(1, pages + 1):
        r = _get(LSJZ_URL, {"fundCode": code, "pageIndex": str(page), "pageSize": "20"},
                 {"Referer": "https://fundf10.eastmoney.com/"}, timeout=12, retries=2, pause=0.8)
        js = r.json()
        lst = (js.get("Data") or {}).get("LSJZList") or []
        if not lst:
            break
        for x in lst:
            d = str(x.get("FSRQ") or "")[:10]
            nav = _num(x.get("DWJZ"))
            if d and nav:
                out[d] = round(nav, 4)
        if len(lst) < 20:
            break
        if page < pages:
            _sleep((0.15, 0.3))
    if not out:
        raise RuntimeError(f"lsjz 无数据 ({code})")
    return out


# ─── 历史存取 ───────────────────────────────────────────────────────────────

def load_hist():
    if HIST_FILE.exists():
        try:
            h = json.loads(HIST_FILE.read_text(encoding="utf-8"))
            if isinstance(h.get("share"), dict) and isinstance(h.get("nav"), dict):
                return h
        except Exception as exc:
            print(f"  ⚠️ 历史文件损坏，重建 ({exc.__class__.__name__})")
    return {"share": {}, "nav": {}}


def save_hist(hist):
    cal = sorted(hist["share"].keys())
    if len(cal) > KEEP_DATES:
        keep_from = cal[-KEEP_DATES]
        hist["share"] = {d: m for d, m in hist["share"].items() if d >= keep_from}
        for c, series in list(hist["nav"].items()):
            hist["nav"][c] = {d: v for d, v in series.items() if d >= keep_from}
    HIST_FILE.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(hist, ensure_ascii=False, separators=(",", ":"))
    HIST_FILE.write_text(body, encoding="utf-8")


# ─── 代表 ETF 选择 ──────────────────────────────────────────────────────────

def _etf_type_key(v):
    if isinstance(v, list):
        return str(v[0]) if v else ""
    return str(v or "")


def pick_reps(fs_rows):
    """按跟踪指数分组取成交额最大的 ETF；无跟踪指数的按 ETF 类型（货币/主动）兜底。"""
    groups, other = {}, {}
    for r in fs_rows:
        code = str(r.get("SECURITY_CODE") or "")
        if not code:
            continue
        ic = r.get("INDEX_CODE")
        ic = str(ic) if ic else ""
        if ic:
            groups.setdefault(ic, {"index": ic, "index_name": str(r.get("INDEX_NAME") or ic), "rows": []})
            groups[ic]["rows"].append(r)
        else:
            k = _etf_type_key(r.get("ETF_TYPE_CODE"))
            other.setdefault(k, []).append(r)
    reps = []
    for g in groups.values():
        g["rows"].sort(key=lambda x: _num(x.get("DEAL_AMOUNT")) or 0, reverse=True)
        reps.append((g["index"], g["index_name"], g["rows"][0]))
    for k, rows in other.items():
        rows.sort(key=lambda x: _num(x.get("DEAL_AMOUNT")) or 0, reverse=True)
        label = OTHER_GROUP_LABELS.get(k, f"其他ETF（类型 {k or '?'}）")
        reps.append((f"OTHER_{k}", label, rows[0]))
    reps.sort(key=lambda t: _num(t[2].get("DEAL_AMOUNT")) or 0, reverse=True)
    return reps


def _share_em(r):
    v = _num(r.get("DEC_TOTALSHARE"))
    return None if v is None else round(v / 1e8, 6)


def _nav_em(r):
    """东财筛选器隐含单位净值 = 规模(亿元) / 份额(亿份)。"""
    share = _num(r.get("DEC_TOTALSHARE"))
    size = _num(r.get("DEC_NAV"))
    if not share or not size or share <= 0:
        return None
    return round(size / (share / 1e8), 4)


# ─── 回填 ───────────────────────────────────────────────────────────────────

def backfill(hist, fs_rows, reps):
    """一次性回填近 25 个交易日的份额+净值历史（可断点续跑）。"""
    t0 = time.time()
    # 交易日历：优先用 159915 的份额披露序列，深交所不可达时退回已有历史日期
    dates = sorted(hist["share"].keys())[-25:]
    try:
        probe = fetch_szse_jjm("159915", (datetime.now() - timedelta(days=60)).strftime("%Y-%m-%d"),
                               datetime.now().strftime("%Y-%m-%d"))
        _sleep(REQ_GAP)
        if probe:
            dates = sorted(probe)[-25:]
    except Exception as exc:
        print(f"  ⚠️ 深交所日历探针失败 ({exc.__class__.__name__})，沿用已有历史日期 {len(dates)} 个")
    if not dates:
        print("  ⚠️ 无法取得交易日历，跳过回填")
        return
    tracked = {str(r.get("SECURITY_CODE")) for _, _, r in reps}
    cal = sorted(set(hist["share"].keys()) | set(dates))
    print(f"  回填区间 {dates[0]} ~ {dates[-1]}（{len(dates)} 个交易日, 代表ETF {len(tracked)} 只）")

    # 1) 上交所：按日查询全部沪市 ETF 份额
    n_sse = 0
    for i, d in enumerate(dates):
        have = hist["share"].get(d) or {}
        # 沪市代码 5 开头；该日已有任一沪市代表 → 视为已回填
        if any(c in have for c in tracked if c.startswith(("5", "6"))):
            continue
        try:
            _, m = fetch_sse_shares(d)
            slot = hist["share"].setdefault(d, {})
            slot.update({c: v for c, v in m.items() if c in tracked})
            n_sse += 1
            print(f"    SSE {d}: {len(slot)} 只")
        except Exception as exc:
            print(f"    ⚠️ SSE {d} 失败 ({exc.__class__.__name__}: {exc})")
        _sleep(REQ_GAP)
        if i % 5 == 4:
            save_hist(hist)
    save_hist(hist)

    # 2) 净值历史：逐只代表 ETF（东财天天基金 lsjz）
    all_codes = sorted(tracked)
    n_nav = 0
    fail_streak = 0
    for i, c in enumerate(all_codes):
        nav = hist["nav"].get(c) or {}
        if dates[-1] in nav and dates[0] in nav:
            continue
        try:
            m = fetch_lsjz(c)
            slot = hist["nav"].setdefault(c, {})
            slot.update(m)
            n_nav += 1
            fail_streak = 0
        except Exception as exc:
            fail_streak += 1
            print(f"    ⚠️ lsjz {c} 失败 ({exc.__class__.__name__}: {exc})")
            if fail_streak >= 8:
                print("    ❌ lsjz 连续失败过多，中止净值回填（稍后重跑可续）")
                break
        _sleep(LSJZ_GAP)
        if i % 20 == 19:
            save_hist(hist)
            print(f"    净值 {i+1}/{len(all_codes)} (新拉 {n_nav}, 已用 {time.time()-t0:.0f}s)")
    save_hist(hist)

    # 3) 深交所：逐只代表 ETF 拉份额历史（连续失败视为被限流，跳过待下次重跑）
    sz_codes = sorted(c for c in tracked if c.startswith("1"))
    n_jjm = 0
    fail_streak = 0
    for i, c in enumerate(sz_codes):
        have = {d for d in cal if c in (hist["share"].get(d) or {})}
        if dates[-1] in have and len(have) > 1:
            continue
        try:
            m = fetch_szse_jjm(c, dates[0], dates[-1])
            for d, v in m.items():
                hist["share"].setdefault(d, {})[c] = v
            n_jjm += 1
            fail_streak = 0
        except Exception as exc:
            fail_streak += 1
            print(f"    ⚠️ SZSE {c} 失败 ({exc.__class__.__name__}: {exc})")
            if fail_streak >= 3:
                print("    ❌ SZSE 连续失败（疑被限流），跳过剩余深市份额回填，稍后重跑可续")
                break
        _sleep((0.35, 0.65))
        if i % 10 == 9:
            save_hist(hist)
            print(f"    SZSE 份额 {i+1}/{len(sz_codes)} (新拉 {n_jjm}, 已用 {time.time()-t0:.0f}s)")

    save_hist(hist)
    print(f"  回填完成: SSE 新拉 {n_sse} 日, 净值 {n_nav} 只, SZSE 份额 {n_jjm} 只, 耗时 {time.time()-t0:.0f}s")


# ─── 缺口自愈（换代表/局部失败时最多补 HEAL_CAP 次请求）────────────────────────

def heal(hist, reps, pacer):
    tracked = [str(r.get("SECURITY_CODE")) for _, _, r in reps]
    cal = sorted(hist["share"].keys())
    if not cal:
        return
    need_dates = cal[-25:]

    # 份额缺口
    # 深市：按只补——最新披露日缺失或完全无历史才补（新上市 ETF 早期无数据属正常）
    # 沪市：按日补——仅当某日覆盖率不足峰值一半（整日抓取失败）才补
    latest = need_dates[-1]
    missing_szse = []
    for c in tracked:
        if not c.startswith("1"):
            continue
        have = [d for d in need_dates if c in (hist["share"].get(d) or {})]
        if not have or have[-1] != latest:
            missing_szse.append(c)
    sse_tracked = [c for c in tracked if not c.startswith("1")]
    sse_cover = {d: sum(1 for c in sse_tracked if c in (hist["share"].get(d) or {})) for d in need_dates}
    sse_peak = max(sse_cover.values()) if sse_cover else 0
    missing_sse = {d for d, k in sse_cover.items() if sse_peak and k < sse_peak * 0.5}
    sz_fail = 0
    for c in missing_szse:
        if not pacer.take():
            break
        try:
            m = fetch_szse_jjm(c, need_dates[0], need_dates[-1])
            for d, v in m.items():
                hist["share"].setdefault(d, {})[c] = v
            sz_fail = 0
            print(f"  🩹 补深市份额 {c}: {len(m)} 日")
        except Exception as exc:
            sz_fail += 1
            print(f"  ⚠️ 补深市份额 {c} 失败 ({exc.__class__.__name__})")
            if sz_fail >= 3:
                print("  ❌ 深交所连续失败，放弃本轮剩余深市缺口（下轮再补）")
                break
        _sleep((0.2, 0.4))
    sse_fail = 0
    for d in sorted(missing_sse):
        if not pacer.take():
            break
        try:
            _, m = fetch_sse_shares(d)
            slot = hist["share"].setdefault(d, {})
            slot.update({c: v for c, v in m.items() if c in set(tracked)})
            sse_fail = 0
            print(f"  🩹 补沪市份额 {d}: {len(m)} 只")
        except Exception as exc:
            sse_fail += 1
            print(f"  ⚠️ 补沪市份额 {d} 失败 ({exc.__class__.__name__})")
            if sse_fail >= 3:
                print("  ❌ 上交所连续失败，放弃本轮剩余沪市缺口（下轮再补）")
                break
        _sleep(REQ_GAP)

    # 净值缺口（只补份额序列里需要的日期）
    ls_fail = 0
    for c in tracked:
        share_s = {d: hist["share"][d][c] for d in hist["share"] if c in hist["share"][d]}
        if not share_s:
            continue
        nav = hist["nav"].get(c) or {}
        last = max(share_s)
        if last not in cal:
            continue
        i = cal.index(last)
        targets = [cal[i - k] for k in DELTA_K if i - k >= 0]
        targets.append(last)
        if all(t in nav for t in targets if t in share_s):
            continue
        if not pacer.take():
            break
        try:
            m = fetch_lsjz(c)
            hist["nav"].setdefault(c, {}).update(m)
            ls_fail = 0
            print(f"  🩹 补净值 {c}: {len(m)} 日")
        except Exception as exc:
            ls_fail += 1
            print(f"  ⚠️ 补净值 {c} 失败 ({exc.__class__.__name__})")
            if ls_fail >= 5:
                print("  ❌ 净值接口连续失败，放弃本轮剩余净值缺口（下轮再补）")
                break
        _sleep(LSJZ_GAP)


# ─── 快照组装 ───────────────────────────────────────────────────────────────

def _deltas(series, cal, cal_idx):
    if not series:
        return None, None, None, None
    last = max(series)
    if last not in cal_idx:
        return series[last], None, None, None
    i = cal_idx[last]
    cur = series[last]
    out = []
    for k in DELTA_K:
        prev = series.get(cal[i - k]) if i - k >= 0 else None
        out.append(None if prev is None else round(cur - prev, 4))
    return cur, out[0], out[1], out[2]


def build_snapshot(fs_rows, reps, hist):
    cal = sorted(hist["share"].keys())
    cal_idx = {d: i for i, d in enumerate(cal)}
    rows = []
    for ic, iname, r in reps:
        code = str(r.get("SECURITY_CODE"))
        share_s = {d: m[code] for d, m in hist["share"].items() if code in m}
        nav_s = hist["nav"].get(code) or {}
        size_s = {d: round(share_s[d] * nav_s[d], 6) for d in share_s if d in nav_s}
        if not share_s:
            # 交易所数据缺失时的兜底：只用东财快照（无变化值）
            sh = _share_em(r)
            nv = _nav_em(r)
            share_s = {cal[-1]: sh} if (sh is not None and cal) else {}
            size_s = {cal[-1]: round(sh * nv, 6)} if (sh is not None and nv is not None and cal) else {}
        s_cur, s1, s5, s20 = _deltas(share_s, cal, cal_idx)
        z_cur, z1, z5, z20 = _deltas(size_s, cal, cal_idx)
        amt = _num(r.get("DEAL_AMOUNT"))
        row = {
            "code": code,
            "name": str(r.get("SECURITY_NAME_ABBR") or ""),
            "index": ic,
            "index_name": iname,
            "amount": None if amt is None else round(amt / 1e8, 2),
            "pct": _num(r.get("CHANGE_RATE")),
            "price": _num(r.get("NEW_PRICE")),
            "share": None if s_cur is None else round(s_cur, 2),
            "share_d1": None if s1 is None else round(s1, 2),
            "share_d5": None if s5 is None else round(s5, 2),
            "share_d20": None if s20 is None else round(s20, 2),
            "size": None if z_cur is None else round(z_cur, 2),
            "size_d1": None if z1 is None else round(z1, 2),
            "size_d5": None if z5 is None else round(z5, 2),
            "size_d20": None if z20 is None else round(z20, 2),
        }
        rows.append(row)
    rows.sort(key=lambda x: (-(x["share_d5"] if x["share_d5"] is not None else -1e9), x["code"]))
    return cal, rows


def _official_dates(hist):
    """各市场最新披露日：看代表代码前缀覆盖（快照里记录用）。"""
    cal = sorted(hist["share"].keys())
    if not cal:
        return None, None
    last = cal[-1]
    codes = hist["share"].get(last) or {}
    return last, codes


def main(backfill_first=False):
    hist = load_hist()
    fs_rows = fetch_fundselector()
    reps = pick_reps(fs_rows)
    print(f"  ETF 池 {len(fs_rows)} 只 → 指数类型 {len(reps)} 组")

    # 最新官方份额：沪市按日查询 / 深市列表快照 + 探针校验
    sse_date, sse_map, szse_date, szse_map = None, {}, None, {}
    tracked = {str(r.get("SECURITY_CODE")) for _, _, r in reps}
    try:
        sse_date, sse_map = fetch_sse_shares()
        slot = hist["share"].setdefault(sse_date, {})
        slot.update({c: v for c, v in sse_map.items() if c in tracked})
        print(f"  SSE 最新披露日 {sse_date}: {len(sse_map)} 只")
    except Exception as exc:
        print(f"  ⚠️ SSE 最新份额失败 ({exc.__class__.__name__}: {exc})")
    try:
        probe = fetch_szse_jjm("159915", None, None, max_pages=1)
        if probe:
            szse_date = max(probe)
            probe_val = probe[szse_date]
            szse_map = fetch_szse_list()
            if abs((szse_map.get("159915") or 0) - probe_val) <= max(0.001, abs(probe_val) * 1e-5):
                slot = hist["share"].setdefault(szse_date, {})
                slot.update({c: v for c, v in szse_map.items() if c in tracked})
                print(f"  SZSE 最新披露日 {szse_date}: {len(szse_map)} 只")
            else:
                print(f"  ⚠️ SZSE 列表快照与规模报表不一致(159915 {szse_map.get('159915')} vs {probe_val})，本次跳过深市快照")
                szse_map = {}
    except Exception as exc:
        print(f"  ⚠️ SZSE 最新份额失败 ({exc.__class__.__name__}: {exc})")

    # 东财快照与哪个交易所日期对齐 → 该日净值可写入（隐含净值与交易所净值一致已验证）
    fs_by_code = {str(r.get("SECURITY_CODE")): _share_em(r) for r in fs_rows}
    aligned = None
    best = 0.0
    for d, m in ((sse_date, sse_map), (szse_date, szse_map)):
        if not d or not m:
            continue
        n = ok = 0
        for c, v in m.items():
            f = fs_by_code.get(c)
            if f is None:
                continue
            n += 1
            if abs(f - v) <= max(0.0005, abs(v) * 1e-4):
                ok += 1
        if n >= 20:
            ratio = ok / n
            if ratio >= 0.8 and ratio > best:
                best, aligned = ratio, d
    if aligned:
        slot = hist["nav"]
        nv = 0
        for r in fs_rows:
            c = str(r.get("SECURITY_CODE"))
            nav = _nav_em(r)
            if nav:
                slot.setdefault(c, {})[aligned] = nav
                nv += 1
        print(f"  东财快照对齐 {aligned} (份额匹配 {best:.0%})，写入净值 {nv} 只")
    else:
        print("  东财快照与交易所披露日未对齐，跳过净值写入（沿用历史）")

    if backfill_first:
        backfill(hist, fs_rows, reps)

    heal(hist, reps, _Pacer(HEAL_CAP))

    cal, rows = build_snapshot(fs_rows, reps, hist)
    if not cal:
        raise RuntimeError("历史为空，无法生成快照")
    sh_date = sse_date or cal[-1]
    sz_date = szse_date or cal[-1]
    # 用代表 ETF 实际最新日期校正披露日标注
    sh_dates = [max(d for d in hist["share"] if c in hist["share"][d]) for c in tracked if c.startswith(("5", "6")) and any(c in hist["share"][d] for d in hist["share"])]
    sz_dates = [max(d for d in hist["share"] if c in hist["share"][d]) for c in tracked if c.startswith("1") and any(c in hist["share"][d] for d in hist["share"])]
    if sh_dates:
        sh_date = max(sh_dates)
    if sz_dates:
        sz_date = max(sz_dates)
    date = max(sh_date, sz_date)

    ok_rows = sum(1 for x in rows if x["share"] is not None)
    out = {
        "date": date,
        "date_sh": sh_date,
        "date_sz": sz_date,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "count": len(rows),
        "rows": rows,
    }
    body = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "etf_flow.json").write_text(body, encoding="utf-8")
    (DOCS_DIR / "etf_flow.json").write_text(body, encoding="utf-8")
    save_hist(hist)

    n1 = sum(1 for x in rows if x["share_d1"] is not None)
    n5 = sum(1 for x in rows if x["share_d5"] is not None)
    n20 = sum(1 for x in rows if x["share_d20"] is not None)
    missing = sum(1 for x in rows if x["share"] is None or x["size"] is None)
    print(f"  etf_flow.json 已写入: {len(rows)} 组 (份额日 沪{sh_date} 深{sz_date}, 有效份额 {ok_rows}; 日/周/月变化覆盖 {n1}/{n5}/{n20}; 主数据缺失 {missing})")
    top = [x for x in rows if x["share_d5"] is not None][:5]
    for x in top:
        print(f"    {x['code']} {x['name']} [{x['index_name']}] 份额{x['share']} 周变{x['share_d5']:+} 规模{x['size']}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--backfill", action="store_true", help="先回填近 25 个交易日历史")
    args = ap.parse_args()
    sys.exit(main(backfill_first=args.backfill))
