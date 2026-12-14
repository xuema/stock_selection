#!/usr/bin/env python3
"""热门板块成分股快照 (board_top.json)

板块双轨（与 hotlist 页面 TODAY_RULE 保持一致）：
  ①历史强势：RPS5>95 且 RPS10>95 且 RPS20>90 且 今日主力净流入(mf_today_pct>0)；
  ②今日走强：今日主力净流入(mf_today_pct>0)，按净占比降序取前 8（页面默认取前 5）；
两轨按代码去重合并。每板块用 clist 按成交额(f6)降序取前 100 只，原始字段落地，
页面端复用同一套过滤逻辑。页面优先读 docs/board_top.json（含日期/会话校验），
缺失或过期才回退实时 clist，避免浏览器端被东财成分接口风控时整个板块无股票可用。
"""
import json
import os
import random
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

DATA_DIR = Path(os.environ.get("RPS_DATA_DIR") or HERE / "data")
DOCS_DIR = Path(os.environ.get("RPS_DOCS_DIR") or HERE.parent / "docs")

RPS_RULE = (95.0, 95.0, 90.0)
# 与页面 TODAY_RULE 一致：两轨均要求今日主力净流入（mf_today_pct>mf_pct_min），今日轨按净占比降序取前 TOP
TODAY_RULE = {"mf_pct_min": 0.0, "top": 8}
PAGE_SIZE = 100
STOCK_FIELDS = "f12,f14,f6,f21"
GAP_MIN, GAP_MAX = 2.5, 4.1


def _fetch_board_top(bk, retries=3):
    import sector_rps_concept as core
    params = {
        "pn": "1", "pz": str(PAGE_SIZE), "po": "1", "np": "1", "fltt": "2", "invt": "2",
        "fid": "f6", "fs": "b:" + bk, "fields": STOCK_FIELDS,
    }
    for attempt in range(retries):
        payload = core._get_json(core.BASE_BOARD_LIST, params, retries=1, pause=1.0, timeout=12)
        items = core._diff_of(payload)
        if items:
            return items
        if attempt < retries - 1:
            core.rotate_eastmoney_ip()
            time.sleep(random.uniform(GAP_MIN, GAP_MAX))
    return []


def _today_fields(s):
    return (s.get("ret_d1") if isinstance(s.get("ret_d1"), (int, float)) else None,
            s.get("mf_today_pct") if isinstance(s.get("mf_today_pct"), (int, float)) else None)


def load_hot_boards(snap):
    """双轨板块：历史强势（RPS 强且今日主力净流入）+ 今日走强（今日主力净流入前N），去重合并，历史强势在前。"""
    rps_hot = []
    for s in snap.get("sectors", []):
        try:
            r5, r10, r20 = float(s["RPS5"]), float(s["RPS10"]), float(s["RPS20"])
        except (KeyError, TypeError, ValueError):
            continue
        if r5 > RPS_RULE[0] and r10 > RPS_RULE[1] and r20 > RPS_RULE[2]:
            ret1, mfpct = _today_fields(s)
            if mfpct is None or mfpct <= TODAY_RULE["mf_pct_min"]:
                continue
            rps_hot.append({"code": s["code"], "name": s.get("name", ""), "track": "rps",
                            "rps5": r5, "rps10": r10, "rps20": r20,
                            "ret1": ret1, "mfpct": mfpct})
    rps_hot.sort(key=lambda b: (-b["rps5"], -b["rps10"], -b["rps20"]))

    rps_codes = {b["code"] for b in rps_hot}
    today_hot = []
    for s in snap.get("sectors", []):
        code = s.get("code")
        if not code or code in rps_codes:
            continue
        ret1, mfpct = _today_fields(s)
        if mfpct is None or mfpct <= TODAY_RULE["mf_pct_min"]:
            continue
        today_hot.append({"code": code, "name": s.get("name", ""), "track": "today",
                          "rps5": _num_or_none(s.get("RPS5")),
                          "rps10": _num_or_none(s.get("RPS10")),
                          "rps20": _num_or_none(s.get("RPS20")),
                          "ret1": ret1, "mfpct": mfpct})
    today_hot.sort(key=lambda b: -b["mfpct"])
    today_hot = today_hot[:TODAY_RULE["top"]]
    return rps_hot + today_hot


def _num_or_none(v):
    return round(float(v), 2) if isinstance(v, (int, float)) else None


def _write_snapshot(out):
    body = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / "board_top.json").write_text(body, encoding="utf-8")
    (DOCS_DIR / "board_top.json").write_text(body, encoding="utf-8")


def _parse_num(v):
    return v if isinstance(v, (int, float)) else None


def main(force=False):
    rps_path = DATA_DIR / "sector_rps.json"
    if not rps_path.exists():
        print("  ⚠️ 无 sector_rps.json，跳过热门板块成分快照")
        return 0
    try:
        snap = json.loads(rps_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"  ⚠️ 读 sector_rps.json 失败({exc})，跳过热门板块成分快照")
        return 0

    date = snap.get("date") or ""
    session = snap.get("session") or ""
    hot = load_hot_boards(snap)
    codes = [b["code"] for b in hot]
    out_path = DATA_DIR / "board_top.json"

    if not force and out_path.exists():
        try:
            prev = json.loads(out_path.read_text(encoding="utf-8"))
        except Exception:
            prev = None
        if (prev and prev.get("date") == date and prev.get("session") == session
                and [b.get("code") for b in prev.get("boards", [])] == codes
                and not prev.get("failed")):
            print(f"  板块成分快照已是最新({date} {session}，{len(hot)} 个板块)，跳过")
            return 0

    rule_meta = {"rps5": RPS_RULE[0], "rps10": RPS_RULE[1], "rps20": RPS_RULE[2],
                 "today": dict(TODAY_RULE)}
    if not hot:
        out = {"date": date, "session": session,
               "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
               "rule": rule_meta,
               "boards": []}
        _write_snapshot(out)
        print(f"  ⚠️ 当前无符合 RPS 条件的热门板块({date} {session})，快照写空")
        return 0

    import sector_rps_concept as core
    try:
        core.pin_eastmoney_dns()
    except Exception as exc:
        print(f"  ⚠️ DNS 预检失败({exc.__class__.__name__})，继续尝试直连")

    boards = []
    failed = []
    for i, b in enumerate(hot):
        diff = _fetch_board_top(b["code"])
        if diff:
            stocks = []
            for r in diff:
                code = str(r.get("f12") or "")
                if not code:
                    continue
                stocks.append({"f12": code, "f14": str(r.get("f14") or ""),
                               "f6": _parse_num(r.get("f6")), "f21": _parse_num(r.get("f21"))})
            if stocks:
                boards.append({**b, "stocks": stocks})
                tag = "今日走强" if b.get("track") == "today" else "历史强势"
                print(f"  ✅ [{tag}] {b['code']} {b['name']}: {len(stocks)} 只")
            else:
                failed.append(b["code"])
                print(f"  ⚠️ {b['code']} {b['name']}: 返回数据无有效股票")
        else:
            failed.append(b["code"])
            print(f"  ⚠️ {b['code']} {b['name']}: 抓取失败")
        if i < len(hot) - 1:
            time.sleep(random.uniform(GAP_MIN, GAP_MAX))

    if not boards:
        print("  ❌ 所有热门板块成分抓取失败，保留上一版 board_top.json")
        return 1

    out = {"date": date, "session": session,
           "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
           "rule": rule_meta,
           "boards": boards}
    if failed:
        out["failed"] = failed
    _write_snapshot(out)
    print(f"  board_top.json 已写入: {len(boards)} 个板块"
          + (f"（失败 {len(failed)} 个）" if failed else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(force="--force" in sys.argv))
