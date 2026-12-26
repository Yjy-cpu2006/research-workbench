"""评估侧人工复核反馈账本（P4-R4）。

与 19:40 的 quarantine_review.jsonl 同构，但面向 19:00 的 keep/skip/unsure
判断：用户把某篇标为误判时追加一条 owner 记录，累计 >=3 个**不同文献**的
同类原因才生成候选规则供人工确认。只写账本与 proposals，绝不自动改词表/规则
（reality-gated promotion，沿用 quality_gate.propose_rules 的原则）。
"""
from __future__ import annotations

import collections
import datetime
import json
from pathlib import Path

VALID_DECISIONS = frozenset({"keep", "skip", "unsure"})


def _norm_ident(ident: str) -> str:
    """去 doi:/pmid:/pmcid: 前缀后大写，与 daily_watch 标识口径一致。"""
    s = (ident or "").strip().upper()
    for prefix in ("DOI:", "PMID:", "PMCID:"):
        if s.startswith(prefix):
            return s[len(prefix):].strip()
    return s


def record_review(ledger: Path, ident: str, decision: str, reason: str,
                  title: str = "", provenance: str = "owner") -> dict:
    """追加一条人工复核记录；同 ident + decision + reason 不重复计数。"""
    ident = _norm_ident(ident)
    decision = (decision or "").strip().lower()
    reason = (reason or "").strip()
    if not ident:
        raise ValueError("--review-ident 不能为空")
    if decision not in VALID_DECISIONS:
        raise ValueError("--review-decision 只能是 keep / skip / unsure")
    if not reason:
        raise ValueError("--review-reason 不能为空（累计 >=3 篇同类原因才会生成候选规则）")

    ledger = Path(ledger)
    ledger.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict] = []
    if ledger.is_file():
        for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                existing.append(json.loads(line))
            except ValueError:
                continue
    for r in existing:
        if (_norm_ident(r.get("ident")) == ident
                and r.get("decision") == decision
                and r.get("reason") == reason):
            return {"recorded": False, "duplicate": True, "total": len(existing)}

    rec = {
        "at": datetime.datetime.now().isoformat(timespec="seconds"),
        "provenance": provenance, "ident": ident, "decision": decision,
        "reason": reason, "title": (title or "").strip()[:200],
    }
    with ledger.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return {"recorded": True, "duplicate": False, "total": len(existing) + 1, "record": rec}


def summarize(ledger: Path, min_count: int = 3) -> dict:
    """只读统计与候选规则；候选规则须 >=min_count 篇不同 owner 文献命中同类原因。"""
    ledger = Path(ledger)
    rows: list[dict] = []
    if ledger.is_file():
        for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    counts = collections.Counter()
    idents = collections.defaultdict(set)
    samples = collections.defaultdict(list)
    for r in rows:
        if r.get("provenance") != "owner":
            continue
        key = str(r.get("reason") or "").split("：")[0][:60]
        if key:
            counts[key] += 1
            idents[key].add(_norm_ident(r.get("ident")))
            if len(samples[key]) < 5:
                samples[key].append(r.get("title") or r.get("ident") or "")
    # 同一篇反复记录不刷阈值：按不同 ident 计数
    proposals = {k: {"distinct_items": len(idents[k]), "records": counts[k],
                     "samples": samples[k]}
                 for k in idents if len(idents[k]) >= min_count}
    return {
        "total": len(rows),
        "by_decision": dict(collections.Counter(r.get("decision") for r in rows)),
        "proposals": proposals,
        "min_count": min_count,
    }
