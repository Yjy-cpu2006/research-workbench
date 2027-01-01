# -*- coding: utf-8 -*-
"""manual_retrieval.py —— 付费墙/非 OA 文献人工补下载清单（P1-3）。

每轮 harvest 结束后，把「PDF 未获取到 且 无 PMC 全文文本兜底」的条目输出为
D:/StudyLab/literature/reports/manual_retrieval_list.md：
  - 与日报同目录，不被 refresh_inventory.py 的文献卡片扫描污染；
  - 按 DOI 合并近 7 天 SQLite 中的未获取条目，避免今天补下、明天被覆盖；
  - 一旦某 DOI 在任意一轮成功拿到 PDF 或全文文本，即从清单消失；
  - 按「主题方向 → DOI」排序，附标题/年份/DOI/PMCID/原文链接/失败原因，
    供用户用学校 VPN 或机构账号合法补下载后按「年份/方向」命名归档。
"""
from __future__ import annotations

import datetime as dt
import html
from collections import defaultdict
from pathlib import Path


def _norm_doi(s: str) -> str:
    return (s or "").strip().lower()


def _key(p: dict) -> str:
    doi = _norm_doi(p.get("doi", ""))
    return "doi:" + doi if doi else "title:" + (p.get("title", "") or "").strip().lower()[:80]


def _is_resolved(p: dict) -> bool:
    """条目是否已拿到 PDF / 全文文本（含「已存在」这种下载器判成功的情形）。"""
    if p.get("pdf_downloaded") or p.get("fulltext_text") or p.get("fulltext_text_path"):
        return True
    status = str(p.get("pdf_status") or "")
    return status.startswith("已存在") or status.startswith("已下载")


def collect_rows(result: dict, store=None, lookback_days: int = 7,
                 today: dt.date | None = None) -> list[dict]:
    """合并本轮失败条目与近 N 天库中仍未获取的条目，按 DOI/标题去重。

    两遍扫描：先收集两处来源里所有「已解决」标识，再收集失败条目；
    成功的 DOI 具有最高优先级，避免陈旧的 harvest_state.json 把已补下的条目重新带回清单。
    """
    today = today or dt.date.today()
    cutoff = (today - dt.timedelta(days=lookback_days)).isoformat()
    by_key: dict[str, dict] = {}
    resolved: set[str] = set()
    records: list[tuple[dict, str, str]] = []

    # 1) 历史：从 SQLite 读取近 N 天条目（失败自动降级为空）
    if store is not None and getattr(store, "enabled", False):
        try:
            from contextlib import closing
            with closing(store._connect()) as conn:
                rows = conn.execute("""
                    SELECT r.run_id, r.base_date, p.title, p.doi, p.pmcid, p.date,
                           p.year, p.topics_json, p.url, p.pdf_status, p.fulltext_text_path,
                           p.card_path, p.pdf_path, p.archived_dir, p.pdf_downloaded
                    FROM papers p JOIN runs r ON p.run_id=r.run_id
                    WHERE r.base_date >= ? AND r.status='ok'
                """, (cutoff,)).fetchall()
                import json as _json
                for row in rows:
                    p = dict(row)
                    try:
                        p["topics"] = _json.loads(p.get("topics_json") or "[]")
                    except Exception:
                        p["topics"] = []
                    records.append((p, p["run_id"], p["base_date"]))
        except Exception:
            pass

    # 2) 本轮（状态文件）补充覆盖
    run_id = result.get("run_id", "")
    since = result.get("base_date", today.isoformat())
    for p in result.get("papers", []):
        records.append((p, run_id, since))

    # 第一遍：先锁定所有已解决标识（成功优先）
    for p, _, _ in records:
        if _is_resolved(p):
            resolved.add(_key(p))
            # SQLite 中补下载成功后可能记录了卡片的旧路径，检查同目录是否已有 PDF
            for candidate in (p.get("pdf_path"), p.get("card_path")):
                if candidate:
                    base = Path(candidate).with_suffix("")
                    if base.with_suffix(".pdf").exists() or base.with_suffix(".fulltext.md").exists():
                        resolved.add(_key(p))

    # 第二遍：收集仍未获取的条目，保留信息更全的一条
    for p, rid, date_str in records:
        k = _key(p)
        if k in resolved:
            continue
        prev = by_key.get(k)
        if prev is None or (bool(p.get("doi")), len(str(p.get("pdf_status", "")))) > (
                bool(prev.get("doi")), len(str(prev.get("reason", "")))):
            by_key[k] = {
                "title": (p.get("title") or "").strip(),
                "doi": (p.get("doi") or "").strip(),
                "pmcid": (p.get("pmcid") or "").strip(),
                "date": (p.get("date") or p.get("year") or "")[:10],
                "topics": p.get("topics") or [],
                "url": (p.get("url") or "").strip(),
                "reason": str(p.get("pdf_status") or p.get("pdf_status_detail") or "未获取")[:160],
                "run_id": rid,
                "first_seen": date_str,
            }

    return sorted(by_key.values(), key=lambda x: (
        x["topics"][0] if x["topics"] else "其他", x["doi"] or x["title"].lower()))


def render_markdown(rows: list[dict], run_id: str, generated_at: str) -> str:
    """生成 A4 可读的 Markdown 清单；按主题分组，避免宽表格。"""
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[r["topics"][0] if r["topics"] else "其他"].append(r)
    out = [
        "# 付费墙 / 非 OA 文献人工补下载清单",
        "",
        f"> 生成时间：{generated_at} ｜ 最近轮次：{run_id or '-'} ｜ 待补 {len(rows)} 篇",
        "> 范围：近 7 天 PDF 未获取且无 PMC 全文文本兜底的条目；按 DOI 合并，成功获取后自动移除。",
        "> 建议：用学校 VPN / 机构账号从出版社官网合法下载，或走馆际互借；"
        "补下后按「年份/方向/年份_标题.pdf」放入文献库即可。",
        "",
    ]
    if not rows:
        out.append("_当前无待人工补下载的条目。_")
        return "\n".join(out) + "\n"
    for topic in sorted(groups):
        out += [f"## {topic}（{len(groups[topic])} 篇）", ""]
        for i, r in enumerate(groups[topic], 1):
            title = html.unescape(r["title"] or "(无标题)")
            doi = r["doi"] or "-"
            link = r["url"] or (f"https://doi.org/{r['doi']}" if r["doi"] else "-")
            out += [
                f"### {i}. {title}",
                f"- 发表日期：{r['date'] or '-'} ｜ DOI：`{doi}` ｜ PMCID：{r['pmcid'] or '-'}",
                f"- 原文链接：{link}",
                f"- 失败原因：{r['reason']}（轮次 {r['run_id']}）",
                "",
            ]
    return "\n".join(out) + "\n"


def write_list(report_dir: Path, result: dict, store=None, *,
               run_id: str = "", generated_at: str = "",
               lookback_days: int = 7, today: dt.date | None = None) -> tuple[Path, int]:
    """落盘清单，返回 (路径, 条目数)。"""
    report_dir = Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    generated_at = generated_at or dt.datetime.now().isoformat(timespec="seconds")
    rows = collect_rows(result, store, lookback_days=lookback_days, today=today)
    path = report_dir / "manual_retrieval_list.md"
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(render_markdown(rows, run_id or result.get("run_id", ""), generated_at),
                   encoding="utf-8")
    tmp.replace(path)
    return path, len(rows)
