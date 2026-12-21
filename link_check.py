# -*- coding: utf-8 -*-
"""P2-2 下载链接可达性抽检（低频、非全量）。

每月抽检最多 10 条外部链接（DOI/PMC/原文/PubMed），用标准库 urllib 探测，
结果写 tasks_state/link_check_state.json，供 refresh_inventory.py 在清单里标注失效链接。

策略：
  - 只在「本月尚未抽检」时真正联网；同月重复运行直接跳过（幂等、省流量）。
  - 用当月字符串做随机种子，抽样可复现；不实时全量检查（耗时且易被反爬）。
  - 单条 8s 超时、GET 只取前 2KB；失败降级为 unknown，不误判。
  - 不阻断任何主流程：任何异常都吞掉，退出码恒 0。

用法：
  python link_check.py            # 本月未检则抽检
  python link_check.py --force    # 强制重检（覆盖本月记录）
  python link_check.py --dry-run  # 只列将抽样的链接，不联网、不写盘
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import random
import re
import ssl
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import workbench_paths as wp

ROOT = wp.DEST_ROOT
STATE_DIR = wp.STATE_DIR
STATE = wp.STATE_LINK_CHECK
SAMPLE_N = 10
TIMEOUT = 8
UA = "Mozilla/5.0 WorkBuddy-LinkCheck/1.0"

_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE

EXCLUDE = {"全任务成果清单.html", "采集归档验收报告.html", "定时任务优化方案.html"}


def log(msg: str):
    if sys.stdout:
        print(msg, flush=True)


def collect_external_links() -> list[dict]:
    """扫描卡片的「## 下载链接」小节，收集外部链接（跳过本地 PDF）。"""
    out = []
    for md in ROOT.rglob("*.md"):
        if md.name in EXCLUDE:
            continue
        try:
            text = md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if "## 下载链接" not in text:
            continue
        seg = text.split("## 下载链接", 1)[1].split("\n## ", 1)[0]
        for label, url in re.findall(r"-\s*\[([^\]]+)\]\((https?://[^)]+)\)", seg):
            if url.startswith("https://doi.org/") or "pmc.ncbi.nlm.nih.gov" in url \
                    or "pubmed.ncbi.nlm.nih.gov" in url or label == "原文":
                out.append({"card": md.relative_to(ROOT).as_posix(), "label": label, "url": url})
    return out


def probe(url: str) -> str:
    """返回 ok / dead / unknown。"""
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL) as r:
            return "ok" if r.status < 400 else "unknown"
    except urllib.error.HTTPError as e:
        # 403/429 多为反爬，不等于链接失效
        return "unknown" if e.code in (401, 403, 429, 405) else "dead"
    except Exception:
        return "unknown"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--force", action="store_true", help="强制重检（覆盖本月记录）")
    ap.add_argument("--dry-run", action="store_true", help="只列抽样链接，不联网不写盘")
    args = ap.parse_args()

    month = dt.date.today().strftime("%Y-%m")
    if STATE.exists() and not args.force:
        try:
            prev = json.loads(STATE.read_text(encoding="utf-8"))
            if prev.get("month") == month:
                log(f"link_check：本月（{month}）已抽检 {len(prev.get('results', []))} 条，跳过")
                return
        except Exception:
            pass

    links = collect_external_links()
    log(f"link_check：收集外部链接 {len(links)} 条")
    if not links:
        return

    random.seed(month)
    sample = random.sample(links, min(SAMPLE_N, len(links)))
    if args.dry_run:
        for s in sample:
            log(f"  [dry] {s['label']:6} {s['url']}")
        return

    results = []
    for s in sample:
        status = probe(s["url"])
        results.append({**s, "status": status, "checked_at": dt.datetime.now().isoformat(timespec="seconds")})
        log(f"  [{status:7}] {s['label']:6} {s['url'][:90]}")

    dead = sum(1 for r in results if r["status"] == "dead")
    payload = {
        "month": month,
        "checked_at": dt.datetime.now().isoformat(timespec="seconds"),
        "sample_n": len(results),
        "dead_n": dead,
        "results": results,
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"link_check：抽检 {len(results)} 条，失效 {dead} 条，结果写入 {STATE}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"link_check 异常（不阻断）: {type(e).__name__}: {str(e)[:120]}")
    sys.exit(0)
