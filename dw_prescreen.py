"""评估前的轻量相关性预筛（P4-R2）。

目标：把送进 Ollama 的候选压到 EVAL_MAX 以内，控制单轮 CPU/内存占用。
本机实测（i5-13420H / 可用内存约 5.4GB）：逐篇评估 17-20s，25 篇耗 7m23s，
约占 13:05 轮总时长 47%。不并发推理（会触发 Ollama 换驻超时），
因此只在评估侧做「确定性词面打分 + 课题多样性保底」的零依赖预筛。

设计边界：
- 纯函数，不读写文件、不调网络、不依赖 daily_watch 全局，便于独立单测；
- 只做截断排序，不改候选内容；候选数 <= limit 时原样返回（零行为变化）；
- 预筛是「成本取舍」而非「判断替代」：每个 _query 至少保底 1 篇，
  含 Chlorella / 小球藻的候选额外加权，避免把 focus 方向误杀；
- 真正的 keep/skip 判断仍由 paper_eval（Ollama）完成。
"""

from __future__ import annotations

# 词面权重：按「主题相关性」而非「是否 OA」打分，OA 可得性由全文阶段处理
_WEIGHTS = (
    (6, ("chlorella", "小球藻")),
    (3, ("microalga", "micro-alga", "micro alga", "微藻", "algae", "藻类", "spirulina", "藻")),
    (2, ("pharmaceut", "bioactiv", "antioxid", "therapeutic", "drug", "药学", "药物", "药")),
    (2, ("bioprocess", "cultivat", "ferment", "bioreactor", "scale-up", "scale up",
         "downstream", "upstream", "cmc", "工艺", "放大", "培养")),
    (1, ("wastewater", "nutrient", "removal", "flocculation", "lipid", "protein",
         "phycocyanin", "废水", "去除")),
)


def _candidate_text(p: dict) -> str:
    """拼标题与摘要（兼容各检索源的字段名），只用于词面打分。"""
    parts = []
    for k in ("title", "display_name", "abstract", "summary", "snippet", "_abstract"):
        v = p.get(k)
        if isinstance(v, str) and v:
            parts.append(v)
    return " ".join(parts).lower()


def prescreen_score(p: dict, focus_chlorella: bool = False) -> float:
    """确定性相关性分；同一词族只计一次，避免堆词刷分。"""
    text = _candidate_text(p)
    if not text:
        return 0.0
    score = 0.0
    for weight, words in _WEIGHTS:
        if any(w in text for w in words):
            score += weight
            if focus_chlorella and weight == 6:
                score += 4
    return score


def prescreen(candidates: list[dict], limit: int,
              focus_chlorella: bool = False) -> tuple[list[dict], dict]:
    """在多样性保底的前提下按分数截断到 <= limit 篇。

    返回 (保留列表, 统计字典)。统计字典可直接写进 state / 日志：
    applied / in / out / dropped / min_score / max_score。
    """
    n = len(candidates)
    if limit <= 0 or n <= limit:
        return candidates, {"applied": False, "in": n, "out": n, "dropped": 0}

    scored = [(i, prescreen_score(p, focus_chlorella), p)
              for i, p in enumerate(candidates)]
    # 同分按原顺序（日期降序）稳定排列
    scored.sort(key=lambda x: (-x[1], x[0]))

    # 1) 每个 _query 保底 1 篇最高分，防止某个课题被整体筛掉
    picked_idx: set[int] = set()
    by_query: dict[str, list[tuple[int, float, dict]]] = {}
    for row in scored:
        q = str(row[2].get("_query", "其他"))
        by_query.setdefault(q, []).append(row)
    for rows in by_query.values():
        picked_idx.add(rows[0][0])
        if len(picked_idx) >= limit:
            break

    # 2) 剩余名额按全局分数从高到低补齐
    for i, _score, _p in scored:
        if len(picked_idx) >= limit:
            break
        picked_idx.add(i)

    kept = [p for i, _s, p in scored if i in picked_idx]
    # 输出仍按分数降序：若触发 EVAL_BUDGET_S，优先评到高相关候选
    scores = [s for _i, s, _p in scored if _i in picked_idx]
    return kept, {
        "applied": True, "in": n, "out": len(kept), "dropped": n - len(kept),
        "min_score": min(scores) if scores else 0.0,
        "max_score": max(scores) if scores else 0.0,
    }
