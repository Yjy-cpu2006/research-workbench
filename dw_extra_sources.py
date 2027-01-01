# -*- coding: utf-8 -*-
"""dw_extra_sources.py —— daily_watch 的预印本补充通道（纯标准库，零新依赖）。

2026-12-28 实测跑通的三条通道，仅在显式开关 + 增量模式启用，失败降级为空：
  1. Crossref 预印本 DOI 前缀：Preprints.org(10.20944) / SSRN(10.2139) /
     ChemRxiv(10.26434) / Research Square(10.21203)
  2. Europe PMC 预印本聚合：SRC:PPR，resultType=lite（core 曾 503）
  3. arXiv 官方 Atom API：映射为 Crossref 已注册的 10.48550/arXiv.<id> DOI

输出与 daily_watch 候选 dict 完全兼容，三条硬约束：
  - source 必须是 doi:/pmid:/pmcid: 前缀（dw_lib._source_key /
    daily_watch._source_to_identifier / Zotero add_by_identifier 只认这三种）；
  - dates 必须含 "updated YYYY-MM-DD"（dw_lib._filter_incremental 只信 updated）；
  - _query 按通道统一命名，避免预筛每查询保底名额被新通道稀释。
"""
from __future__ import annotations

import datetime as dt
import html
import os
import re
import urllib.parse
import xml.etree.ElementTree as ET

import harvest_http


def _crossref_ua() -> str:
    """Crossref 对 harvest_http 默认 UA 里的占位 mailto 返回 429（实测）。

    与 R3 口径一致：联系邮箱只读环境变量，未配置时用干净 UA，不伪造邮箱。
    """
    mail = (os.environ.get("WORKBENCH_CONTACT_EMAIL")
            or os.environ.get("CROSSREF_MAILTO")
            or os.environ.get("OPENALEX_MAILTO") or "").strip()
    return f"Workbench-Research/1.0 (mailto:{mail})" if mail else "Workbench-Research/1.0"

# Crossref 预印本前缀 × 课题词；每组合只取近 N 天新注册的前若干条
CROSSREF_PREFIXES = (
    ("10.20944", "Preprints.org"),
    ("10.2139", "SSRN"),
    ("10.26434", "ChemRxiv"),
    ("10.21203", "Research Square"),
)
CROSSREF_TERMS = ("Chlorella", "microalgae")
CROSSREF_ROWS = 5

EPMC_PPR_QUERY = (
    '(TITLE_ABS:"Chlorella" OR TITLE_ABS:"小球藻" OR TITLE_ABS:"Chlorella vulgaris")'
    " AND SRC:PPR"
)
ARXIV_QUERY = '(all:Chlorella OR all:microalgae)'

_TAG_RE = re.compile(r"<[^>]+>")
_VER_RE = re.compile(r"v\d+$")


def _log(log_fn, msg: str) -> None:
    if log_fn is not None:
        try:
            log_fn(msg)
        except Exception:
            pass


def _clean(s: str) -> str:
    """清理 Crossref JATS XML / HTML 摘要与空白。"""
    if not s:
        return ""
    return re.sub(r"\s+", " ", html.unescape(_TAG_RE.sub(" ", str(s)))).strip()


def _iso_date(parts) -> str:
    """把 Crossref date-parts（如 [2026, 12, 24]）拼成 YYYY-MM-DD。"""
    if not parts or not isinstance(parts, (list, tuple)):
        return ""
    seq = parts[0] if isinstance(parts[0], (list, tuple)) else parts
    if not seq:
        return ""
    y = str(seq[0]).strip()
    if not re.fullmatch(r"\d{4}", y):
        return ""
    m = str(seq[1]).zfill(2) if len(seq) > 1 and seq[1] else "01"
    d = str(seq[2]).zfill(2) if len(seq) > 2 and seq[2] else "01"
    return f"{y}-{m}-{d}"


def _mk(title: str, doi: str, date: str, abstract: str, authors: str,
        query: str, source_label: str, *, pmid: str = "", pmcid: str = "") -> dict:
    """构造 daily_watch 同结构候选。"""
    return {
        "title": _clean(title).rstrip("."),
        "source": f"doi:{doi}" if doi else (f"pmid:{pmid}" if pmid else f"pmcid:{pmcid}"),
        "authors": _clean(authors)[:300],
        "dates": f"created {date}; updated {date}",
        "abstract": _clean(abstract) or "（无摘要）",
        "_query": query,
        "_source": source_label,
        "pmid": pmid, "pmcid": pmcid, "doi": doi,
    }


def merge_unique(candidates: list[dict], new_items: list[dict],
                 existing_ids: set[str] | None = None) -> int:
    """按 _source_key 去重追加，返回实际追加篇数（调用方同步 searched['candidates']）。"""
    from dw_lib import _source_key
    seen = {k for p in candidates if (k := _source_key(p))}
    excluded = existing_ids or set()
    added = 0
    for p in new_items:
        k = _source_key(p)
        if not k or k in seen or k in excluded:
            continue
        seen.add(k)
        candidates.append(p)
        added += 1
    return added


def run_crossref_preprints(days: int, limit: int = CROSSREF_ROWS,
                           log_fn=None) -> dict:
    """Crossref 四个预印本前缀的近 N 天新注册题录（真实 DOI + 注册日期）。"""
    today = dt.date.today()
    frm = (today - dt.timedelta(days=days)).isoformat()
    seen: set[str] = set()
    out: list[dict] = []
    failed: list[str] = []
    total_q = len(CROSSREF_PREFIXES) * len(CROSSREF_TERMS)

    for prefix, label in CROSSREF_PREFIXES:
        for term in CROSSREF_TERMS:
            params = urllib.parse.urlencode({
                "filter": f"prefix:{prefix},from-created-date:{frm}",
                "query.title": term,
                "rows": limit,
                "sort": "created",
                "order": "desc",
                "select": "DOI,title,created,published,abstract,author,container-title,URL",
            })
            url = "https://api.crossref.org/works?" + params
            try:
                raw = harvest_http.fetch(url, timeout=25, retries=1,
                                         headers={"User-Agent": _crossref_ua()},
                                         accept="application/json")
                import json
                items = json.loads(raw.decode("utf-8"))["message"].get("items", [])
            except Exception as e:
                failed.append(f"{label}:{term}")
                _log(log_fn, f"    ↻ Crossref {label}/{term} 失败：{type(e).__name__}")
                continue
            for it in items:
                doi = str(it.get("DOI") or "").strip()
                if not doi or doi.lower() in seen:
                    continue
                date = (_iso_date(it.get("created", {}).get("date-parts"))
                        or _iso_date(it.get("published", {}).get("date-parts")))
                if not date:
                    continue
                titles = it.get("title") or []
                if not titles:
                    continue
                authors = ", ".join(
                    " ".join(x for x in (a.get("given", ""), a.get("family", "")) if x).strip()
                    for a in (it.get("author") or [])[:5]
                )
                seen.add(doi.lower())
                out.append(_mk(titles[0], doi, date, it.get("abstract") or "",
                               authors, "preprints:crossref", label))
    status = "ok" if not failed else ("error" if len(failed) == total_q else "partial")
    _log(log_fn, f"    Crossref 预印本：{len(out)} 篇（{total_q - len(failed)}/{total_q} 组成功）")
    return {"status": status, "candidates": len(out), "hit_count": len(out),
            "queries": total_q, "failed_queries": len(failed), "_candidates": out}


def run_europepmc_preprints(days: int, limit: int = 10, log_fn=None) -> dict:
    """Europe PMC 预印本（SRC:PPR）近 N 天小球藻题录，resultType=lite 更稳。"""
    today = dt.date.today()
    frm = (today - dt.timedelta(days=days)).isoformat()
    query = f"{EPMC_PPR_QUERY} AND FIRST_PDATE:[{frm} TO {today.isoformat()}]"
    url = ("https://www.ebi.ac.uk/europepmc/webservices/rest/search?"
           + urllib.parse.urlencode({
               "query": query, "format": "json", "pageSize": limit,
               "sort": "FIRST_PDATE_D desc", "resultType": "lite",
           }))
    try:
        import json
        raw = harvest_http.fetch(url, timeout=45, retries=1, accept="application/json")
        data = json.loads(raw.decode("utf-8"))
    except Exception as e:
        _log(log_fn, f"    ↻ Europe PMC 预印本失败：{type(e).__name__}")
        return {"status": "error", "candidates": 0, "hit_count": 0, "_candidates": []}

    hits = data.get("resultList", {}).get("result", []) or []
    out: list[dict] = []
    for r in hits:
        doi = str(r.get("doi") or "").strip()
        pmid = str(r.get("pmid") or "").strip()
        pmcid = str(r.get("pmcid") or "").strip()
        if not (doi or pmid or pmcid):
            rid = str(r.get("id") or "").strip()
            if rid:
                pmid = rid
            else:
                continue
        date = (str(r.get("firstPublicationDate") or "").strip()
                or f"{r.get('pubYear', '')}-01-01")
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
            continue
        out.append(_mk(r.get("title") or "", doi, date,
                       r.get("abstractText") or "", r.get("authorString") or "",
                       "preprints:epmc", "EuropePMC-PPR", pmid=pmid, pmcid=pmcid))
    _log(log_fn, f"    Europe PMC 预印本：命中 {data.get('hitCount', len(hits))}，转入 {len(out)} 篇")
    return {"status": "ok", "candidates": len(out),
            "hit_count": data.get("hitCount", len(hits)), "_candidates": out}


def run_arxiv_recent(days: int, limit: int = 10, log_fn=None) -> dict:
    """arXiv 近 N 天小球藻/微藻预印本，ID 映射为 10.48550/arXiv.<id> DOI。"""
    today = dt.date.today()
    frm = (today - dt.timedelta(days=days)).strftime("%Y%m%d")
    to = today.strftime("%Y%m%d")
    params = urllib.parse.urlencode({
        "search_query": f"{ARXIV_QUERY} AND submittedDate:[{frm}0000 TO {to}2359]",
        "start": 0, "max_results": limit,
        "sortBy": "submittedDate", "sortOrder": "descending",
    })
    url = "http://export.arxiv.org/api/query?" + params
    try:
        raw = harvest_http.fetch(url, timeout=45, retries=1,
                                 accept="application/atom+xml")
        upper = raw[:65536].upper()
        if b"<!DOCTYPE" in upper or b"<!ENTITY" in upper:
            raise ValueError("arXiv 响应含 DTD/实体声明，已拒收")
        xml = ET.fromstring(raw)
    except Exception as e:
        _log(log_fn, f"    ↻ arXiv 预印本失败：{type(e).__name__}")
        return {"status": "error", "candidates": 0, "hit_count": 0, "_candidates": []}

    ns = {"a": "http://www.w3.org/2005/Atom"}
    out: list[dict] = []
    for e in xml.findall("a:entry", ns):
        aid = str(e.findtext("a:id", "", ns) or "").rsplit("/", 1)[-1]
        base = _VER_RE.sub("", aid)
        if not re.fullmatch(r"\d{4}\.\d{4,5}", base):
            continue
        doi = f"10.48550/arXiv.{base}"
        published = str(e.findtext("a:published", "", ns) or "")[:10]
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", published):
            continue
        authors = ", ".join(
            str(a.findtext("a:name", "", ns) or "").strip()
            for a in e.findall("a:author", ns)[:5]
        )
        out.append(_mk(e.findtext("a:title", "", ns) or "", doi, published,
                       e.findtext("a:summary", "", ns) or "", authors,
                       "preprints:arxiv", "arXiv"))
    _log(log_fn, f"    arXiv 预印本：{len(out)} 篇")
    return {"status": "ok", "candidates": len(out), "hit_count": len(out),
            "_candidates": out}
