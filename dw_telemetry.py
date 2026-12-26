"""结构化遥测与回归预警（P4，模块化拆出）。

从 daily_watch.py 抽出的内聚子系统：把每轮运行结果压成可对比记录，
保留 90 天，并与近 7 轮中位数比较输出回归预警。所有 IO 依赖通过参数注入，
不 import daily_watch，避免循环依赖与 mock 面扩大。
"""
from __future__ import annotations

import datetime
import json
from pathlib import Path

RETENTION_DAYS = 90
BASELINE_ROUNDS = 7


def median(vals: list[float]) -> float:
    if not vals:
        return 0.0
    vals = sorted(vals)
    m = len(vals) // 2
    return vals[m] if len(vals) % 2 else (vals[m - 1] + vals[m]) / 2


def metrics_record(state: dict, duration_s: float) -> dict:
    """把一轮运行结果压成可对比的结构化记录，不含摘要全文。"""
    s = state.get("search") or {}
    e = state.get("eval") or {}
    z = e.get("zotero") or {}
    oa = s.get("openalex") or {}
    return {
        "run_id": state.get("run_at", ""),
        "date": (state.get("run_at", "")[:10]),
        "duration_s": round(duration_s, 1),
        "health": (state.get("health") or {}).get("status", "?"),
        "search": {
            "status": s.get("status", "?"),
            "candidates": s.get("candidates", 0),
            "failed_keywords": len(s.get("failed_keywords") or []),
            "openalex": {"http": oa.get("http", {}),
                         "candidates": oa.get("candidates", 0)},
            "europepmc": {k: (s.get("europepmc") or {}).get(k)
                          for k in ("status", "hit_count", "added")},
            "pubscholar": {k: (s.get("pubscholar") or {}).get(k)
                           for k in ("status", "hit_count", "added")},
            "incremental": {k: (s.get("incremental") or {}).get(k)
                            for k in ("window_days", "kept", "relaxed",
                                      "dropped_in_zotero")},
        },
        "eval": {
            "status": e.get("status", "?"),
            "candidates": e.get("candidates", 0),
            "keeps": e.get("keeps", 0), "skips": e.get("skips", 0),
            "unsure": e.get("unsure", 0), "top": len(e.get("top") or []),
        },
        "zotero": {k: z.get(k) for k in
                   ("ok", "imported", "exists", "failed", "skipped",
                    "outage", "queued", "notes", "topics")},
    }


def regression_alerts(rec: dict, prev: list[dict]) -> list[str]:
    """与近 7 轮中位数比较，输出回归预警；样本 <3 轮不下结论。"""
    alerts: list[str] = []
    if len(prev) >= 3:
        base_dur = median([float(h.get("duration_s") or 0) for h in prev])
        if base_dur > 0 and rec["duration_s"] > 2 * base_dur:
            alerts.append(f"耗时 {rec['duration_s']:.0f}s > 近7轮中位数 {base_dur:.0f}s 的 2 倍")
        base_cand = median([float((h.get("search") or {}).get("candidates") or 0)
                            for h in prev])
        if base_cand >= 10 and rec["search"]["candidates"] < 0.5 * base_cand:
            alerts.append(f"检索候选 {rec['search']['candidates']} < 近7轮中位数 {base_cand:.0f} 的 0.5 倍")
    if rec["search"]["failed_keywords"] >= 3:
        alerts.append(f"检索失败关键词 {rec['search']['failed_keywords']} 个")
    return alerts


def append_metrics(state: dict, duration_s: float, metrics_file: Path,
                   today: datetime.date | None = None,
                   log_fn=None) -> list[str]:
    """追加遥测（保留 90 天）并输出回归预警。"""
    rec = metrics_record(state, duration_s)
    metrics_file = Path(metrics_file)
    history: list[dict] = []
    try:
        if metrics_file.is_file():
            history = json.loads(metrics_file.read_text(encoding="utf-8"))
            if not isinstance(history, list):
                history = []
    except Exception:
        history = []
    today = today or datetime.date.today()
    cutoff = (today - datetime.timedelta(days=RETENTION_DAYS)).isoformat()
    history = [h for h in history if isinstance(h, dict)
               and str(h.get("date", "")) >= cutoff]
    prev = [h for h in history if str(h.get("run_id")) != rec["run_id"]][-BASELINE_ROUNDS:]
    alerts = regression_alerts(rec, prev)
    history.append(rec)
    try:
        metrics_file.write_text(json.dumps(history, ensure_ascii=False, indent=2),
                                encoding="utf-8")
    except OSError as e:
        if log_fn:
            log_fn(f"  ⚠ 遥测落盘失败（不阻断主流程）: {e}")
    for a in alerts:
        if log_fn:
            log_fn(f"  ⚠ 回归预警：{a}")
    return alerts
