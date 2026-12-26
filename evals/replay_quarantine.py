# -*- coding: utf-8 -*-
"""replay_quarantine.py —— 隔离案例回放回归集（P1-4）。

用途：每次调整 quality_gate.py / harvest_sources.py 的词表或硬门槛前后跑一次，
检测「改 A 类是否误伤 B 类」。

注意证据边界：cases 是历史实跑隔离卡片的 baseline 快照（按脚本当时判定记录），
不是人工逐条确认的金标准；回放输出的是判定差异与原因，不自动判决对错，
用于把词表改动的影响摆在台面上供人工复核。

用法：
  python evals/replay_quarantine.py --rebuild   # 从隔离目录重建 cases
  python evals/replay_quarantine.py             # 回放并打印差异
  python evals/replay_quarantine.py --json      # 结构化输出
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import quality_gate as qg  # noqa: E402
import workbench_paths as wp  # noqa: E402

CASES_PATH = Path(__file__).resolve().parent / "quarantine_cases.json"
DEFAULT_QUARANTINE = Path("D:/OneDrive/Desktop/Workbuddy每日文献/_隔离待核")


def parse_card(path: Path) -> dict:
    """解析隔离卡片的标题、隔离类别、原因、DOI、摘要等字段。"""
    text = path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    title = lines[0].lstrip("# ").strip() if lines else path.stem
    m = re.search(r"质量复核关口隔离（([^）]+)）：([^\n]*)", text)
    kind = m.group(1).strip() if m else "未知"
    reason = m.group(2).strip() if m else ""
    def field(name):
        mm = re.search(rf"^- {name}：([^\n]*)", text, re.M)
        return mm.group(1).strip() if mm else ""
    abstract = text.split("## 摘要", 1)[1].strip() if "## 摘要" in text else ""
    rel = path.relative_to(path.parents[2]).as_posix() if len(path.parents) > 2 else path.name
    return {
        "title": title, "doi": field("DOI"), "pmcid": field("PMCID"),
        "date": field("发表日期"), "source": field("数据源"),
        "topics": [x.strip() for x in field("建议归档方向").split("/") if x.strip()],
        "url": field("原文链接"), "abstract": abstract[:1200],
        "baseline_kind": kind, "baseline_reason": reason,
        "origin": rel,
    }


def build_cases(quarantine_root: Path = DEFAULT_QUARANTINE,
                out_path: Path = CASES_PATH, dates: list[str] | None = None) -> dict:
    """扫描隔离目录，按标题去重固化为回放集。"""
    dates = dates or ["2026-12-24", "2026-12-25"]
    by_title: dict[str, dict] = {}
    for d in dates:
        folder = Path(quarantine_root) / d
        if not folder.exists():
            continue
        for card in sorted(folder.rglob("*.md")):
            if card.name.endswith(".fulltext.md"):
                continue
            try:
                c = parse_card(card)
            except OSError:
                continue
            if not c["title"]:
                continue
            key = c["title"].strip().lower()
            if key not in by_title:
                c["id"] = f"Q{len(by_title) + 1:03d}"
                c["origins"] = [c.pop("origin")]
                by_title[key] = c
            else:
                by_title[key]["origins"].append(c["origin"])
    data = {
        "schema": "quarantine_cases/v1",
        "note": "历史实跑隔离卡片的 baseline 快照（非人工金标准）；用于词表改动前后的差异审计，不自动判决对错。",
        "collected_at": __import__("datetime").datetime.now().isoformat(timespec="seconds"),
        "dates": dates,
        "count": len(by_title),
        "cases": list(by_title.values()),
    }
    tmp = out_path.with_name(out_path.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(out_path)
    return data


def load_cases(path: Path = CASES_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def replay(data: dict, queries: list[str], relevance_min: int = 3) -> dict:
    """用当前词表重跑全部案例，统计判定变化。"""
    stats = {"total": 0, "same": 0, "to_pass": 0, "kind_changed": 0,
             "reason_changed": 0, "to_offtopic": 0}
    diffs = []
    for c in data.get("cases", []):
        p = {k: c.get(k, "") for k in ("title", "doi", "pmcid", "date", "source", "abstract")}
        st, reason = qg.check(p, queries, relevance_min)
        now = "通过" if st is True else ("边界待核" if st == "borderline" else "明确跑题")
        base = c.get("baseline_kind", "未知")
        stats["total"] += 1
        if now == base:
            stats["same"] += 1
        else:
            if now == "通过":
                stats["to_pass"] += 1
            elif now == "明确跑题" and base != "明确跑题":
                stats["to_offtopic"] += 1
            else:
                stats["kind_changed"] += 1
            diffs.append({"id": c.get("id"), "title": c["title"],
                          "baseline": base, "now": now,
                          "baseline_reason": c.get("baseline_reason", ""),
                          "now_reason": reason})
        if now == base and reason != c.get("baseline_reason", ""):
            stats["reason_changed"] += 1
    return {"stats": stats, "diffs": diffs, "queries": queries,
            "relevance_min": relevance_min}


def main():
    ap = argparse.ArgumentParser(description="隔离案例回放回归集")
    ap.add_argument("--rebuild", action="store_true", help="从隔离目录重建回放集")
    ap.add_argument("--quarantine-root", default=str(DEFAULT_QUARANTINE))
    ap.add_argument("--cases", default=str(CASES_PATH))
    ap.add_argument("--relevance-min", type=int, default=3)
    ap.add_argument("--queries", help="逗号分隔查询词（默认读 radar.json）")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--diff-only", action="store_true")
    args = ap.parse_args()
    cases_path = Path(args.cases)
    if args.rebuild:
        data = build_cases(Path(args.quarantine_root), cases_path)
        if args.json:
            print(json.dumps({"rebuilt": data["count"], "path": str(cases_path)},
                             ensure_ascii=False, indent=2))
        else:
            print(f"回放集已重建：{data['count']} 条 → {cases_path}")
        return 0
    data = load_cases(cases_path)
    queries = [x.strip() for x in args.queries.split(",") if x.strip()] if args.queries else \
        json.loads(wp.RADAR_JSON.read_text(encoding="utf-8")).get("keywords", [])
    res = replay(data, queries, args.relevance_min)
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        s = res["stats"]
        print(f"回放 {s['total']} 条：判定一致 {s['same']}，"
              f"改为通过 {s['to_pass']}，升为明确跑题 {s['to_offtopic']}，"
              f"类别互转 {s['kind_changed']}，原因变化 {s['reason_changed']}")
        for d in res["diffs"]:
            print(f"  [{d['id']}] {d['baseline']} → {d['now']} | {d['title'][:70]}")
            print(f"      baseline: {d['baseline_reason'][:80]}")
            print(f"      now     : {d['now_reason'][:80]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
