"""dw_lib.py —— daily_watch 的纯函数库（R5 渐进式模块化第一步）。

只放不碰运行时状态的函数：不读 STATE_DIR / LOG_DIR / REPORT_DIR，不走 log，
不调 MCP / 子进程 / 网络。入参给什么就算什么，方便单测直接调用。

daily_watch 仍然 `from dw_lib import ...` 以原名导出这些函数，
外部（含测试）继续用 daily_watch._xxx 访问，行为与拆分前一致。
带状态的函数（锁、熔断、队列落盘、Zotero 调用）仍留在 daily_watch.py。
"""
from __future__ import annotations

import datetime
import random
from pathlib import Path

# 单次 MCP 退避上限（秒）；退避算法在 _mcp_backoff，调用方在 daily_watch._mcp_call
MCP_BACKOFF_MAX_S = 60.0


def _pending_enqueue(pending: list[dict], ident: str, paper: dict) -> None:
    """把入库失败的条目加入队列（按 ident 去重），保留补入库所需的最小题录。"""
    ident = (ident or "").strip().lower()
    if not ident or any((x.get("ident") or "").lower() == ident for x in pending):
        return
    pending.append({
        "ident": ident,
        "source": paper.get("source", ""),
        "title": paper.get("title", ""),
        "abstract": (paper.get("abstract") or "")[:500],
        "authors": paper.get("authors", [])[:5],
        "year": paper.get("year", ""),
        "doi": paper.get("doi", ""),
        "added": datetime.date.today().isoformat(),
    })


def _pending_remove(pending: list[dict], ident: str) -> None:
    """补入成功后从队列移除。"""
    ident = (ident or "").strip().lower()
    pending[:] = [x for x in pending if (x.get("ident") or "").lower() != ident]


def _mcp_error_brief(raw: str, limit: int = 300) -> str:
    """从 MCP stderr/traceback 提取真正异常行，避免日志只留截断的 traceback 头。"""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    if not lines:
        return "未知 MCP 错误"
    err_line = next((ln for ln in reversed(lines)
                     if ":" in ln and not ln.startswith("File ")), lines[-1])
    return (err_line or lines[-1])[:limit]


def _mcp_backoff(attempt: int) -> float:
    """指数退避 + 抖动（tenacity wait_exponential_jitter），上限 60s。"""
    return min(MCP_BACKOFF_MAX_S, 20.0 * (2 ** attempt) + random.uniform(0, 5))


def _clean_dates(dates: str) -> str:
    """清洗日期标注：火crawl 的 created 字段偶发未来日期（如 2027），
    只保留可信部分，避免日报里出现"2027-01-01"这种脏数据误导。"""
    if not dates:
        return "未标注"
    import re as _re
    now_year = datetime.datetime.now().year
    parts = []
    for seg in str(dates).split(";"):
        seg = seg.strip()
        if not seg:
            continue
        m = _re.search(r"(20\d{2})-(\d{2})-(\d{2})", seg)
        if m:
            y = int(m.group(1))
            # 未来年份（> 今年+1，容忍 1 年时区/预印本误差）判为脏数据，剔除
            if y > now_year + 1:
                continue
        parts.append(seg)
    return "; ".join(parts) if parts else "未标注（原始日期异常已剔除）"


def _parse_papers_from_file(path: Path, query: str = "") -> list[dict]:
    """从 firebridge 写的 inbox markdown 反解出结构化候选（供评估用）。

    文件结构：'# 查询: <关键词>' 分节，每节下若干 '## 标题 / - **来源**...',
    每篇带真实所属 query（截断时按课题分组用）。
    """
    import re
    text = path.read_text(encoding="utf-8")
    papers = []
    # 文件按 '# 查询: xxx' 分节，每节下若干 '## 标题'。
    # 先按 # 查询 切段，再在每段内按 ## 切论文，保证 _query 是真实所属关键词。
    sections = re.split(r"^# 查询:\s*", text, flags=re.M)
    for sec in sections[1:]:
        sec_lines = sec.splitlines()
        current_query = sec_lines[0].strip() if sec_lines else query
        sec_body = "\n".join(sec_lines[1:])
        for blk in re.split(r"^## ", sec_body, flags=re.M)[1:]:
            lines = [l for l in blk.strip().splitlines() if l.strip()]
            if not lines:
                continue
            title = lines[0].strip()
            source = authors = dates = ""
            abs_lines = []
            for ln in lines[1:]:
                if ln.startswith("- **来源**:"):
                    source = ln[len("- **来源**:"):].strip()
                elif ln.startswith("- **作者**:"):
                    authors = ln[len("- **作者**:"):].strip()
                elif ln.startswith("- **日期**:"):
                    dates = ln[len("- **日期**:"):].strip()
                elif not ln.startswith("-"):
                    abs_lines.append(ln.strip())
            papers.append({"title": title, "source": source or "无来源",
                           "authors": authors, "dates": dates,
                           "_query": current_query,
                           "abstract": " ".join(abs_lines) or "（无摘要）"})
    return papers


def _is_chlorella_paper(paper: dict) -> bool:
    """判断候选是否与小球藻相关（标题/摘要/检索词）。"""
    text = " ".join(str(paper.get(k, "")) for k in
                    ("title", "abstract", "_query")).lower()
    return "chlorella" in text or "小球藻" in text


def _is_english_paper(paper: dict) -> bool:
    """判断候选是否为英文文献：标题含 CJK 汉字即判为中文，否则英文。

    只用标题（语种的强信号，摘要里偶有中文引述会误判）。零依赖。
    """
    title = str(paper.get("title", "") or "")
    return not any("\u4e00" <= ch <= "\u9fff" for ch in title)


def _focus_first(papers: list[dict], enabled: bool,
                 prefer_english: bool = False) -> list[dict]:
    """稳定前置：英文优先（可选） > 小球藻优先（可选）。

    两个开关都关时 key 恒为 (0,0)，稳定排序保持原顺序；不改候选集合。
    只影响 Top5 精选排序，评估与 Zotero 入库链路完全不动。
    """
    if not enabled and not prefer_english:
        return papers

    def key(p: dict):
        lang = (0 if _is_english_paper(p) else 1) if prefer_english else 0
        chloro = (0 if _is_chlorella_paper(p) else 1) if enabled else 0
        return (lang, chloro)

    return sorted(papers, key=key)


def _fulltext_usable(r: dict) -> bool:
    """拒绝 HTTP 错误页伪装成全文：12-25 实测 Springer 503 被落盘为
    feecrawl_Service_Unavailable.md（337 字符）并计为「✓ 全文获取成功」。
    边界：真实元数据卡片亦有数千字符，故只按错误名 + 过短长度双判据过滤。
    """
    if not isinstance(r, dict) or not r.get("ok"):
        return False
    name = str(r.get("path") or "").lower()
    if "service_unavailable" in name or "service unavailable" in name:
        return False
    try:
        if int(r.get("chars") or 0) < 500:
            return False
    except (TypeError, ValueError):
        return False
    return True


def _parse_updated_date(dates: str):
    """从 'created 2027-xx; updated 2026-10-16' 提取真实 updated 日期。
    firecrawl 的 created 字段异常（实测返回未来年份），只信 updated。
    """
    marker = "updated "
    text = dates or ""
    idx = text.find(marker)
    if idx < 0:
        return None
    frag = text[idx + len(marker):].strip().split(";")[0].strip()
    try:
        return datetime.date.fromisoformat(frag)
    except (ValueError, TypeError):
        return None


def _source_key(paper: dict) -> str | None:
    """从 source 提取裸标识（去前缀、大写），与 Zotero 字段比对。
    不依赖 pmcid 反查（反查失败会误判为新论文）。
    """
    s = (paper.get("source") or "").strip()
    low = s.lower()
    for prefix in ("doi:", "pmid:", "pmcid:"):
        if low.startswith(prefix):
            return s[len(prefix):].strip().upper()
    return None


def _normalize_id(val: str, prefix: str) -> str:
    """归一化一个文献标识：DOI 去协议头/小写/去尾标点，PMID/PMCID 去空格大写。"""
    v = (val or "").strip()
    if prefix == "doi:":
        v = v.lower()
        for p in ("https://doi.org/", "http://doi.org/", "doi:"):
            if v.startswith(p):
                v = v[len(p):]
        return v.rstrip(".,;")
    return v.upper()


def _candidate_keys(paper: dict) -> set[str]:
    """取候选的全部归一化标识键（source + doi/pmid 字段）。

    同一篇文献在不同来源可能分别以 PMID 或 DOI 出现（firecrawl 给 DOI、
    EPMC 给 PMID），双字段取键让两类记录能互相命中，避免跨源重复入库。
    """
    keys: set[str] = set()
    src = (paper.get("source") or "").strip()
    low = src.lower()
    for prefix in ("doi:", "pmid:", "pmcid:"):
        if low.startswith(prefix):
            val = _normalize_id(src[len(prefix):], prefix)
            if val:
                keys.add(prefix + val)
    for field, prefix in (("doi", "doi:"), ("pmid", "pmid:")):
        val = _normalize_id(str(paper.get(field) or ""), prefix)
        if val:
            keys.add(prefix + val)
    return keys


def _dedup_candidates(candidates: list[dict]) -> tuple[list[dict], dict]:
    """候选池全局去重：按 DOI/PMID/PMCID 归一化键，同一篇只保留一条。

    背景：主路 run_firebridge 按关键词分批检索，不同批次可能捞到同一篇
    （各批次摘要片段还不同）；现有去重只覆盖 EPMC/PubScholar 追加阶段，
    主路内部重复会一路带进评估 → Top5 → Zotero 重复入库。这里在候选定稿后
    统一去重，重复条目保留摘要更全的一条（EPMC 完整摘要 > 标题级摘要）。
    无任何标识的候选一律保留，不误删。
    """
    kept: list[dict] = []
    key_to_idx: dict[str, int] = {}
    dup_log: list[dict] = []
    for p in candidates:
        keys = _candidate_keys(p)
        hit = next((key_to_idx[k] for k in keys if k in key_to_idx), None)
        if hit is None:
            for k in keys:
                key_to_idx[k] = len(kept)
            kept.append(p)
            continue
        old = kept[hit]
        new_len = len(str(p.get("abstract") or ""))
        old_len = len(str(old.get("abstract") or ""))
        winner = p if new_len > old_len else old
        loser = old if new_len > old_len else p
        dup_log.append({"kept": winner.get("source", ""),
                        "dropped": loser.get("source", "")})
        if winner is p:
            for k in _candidate_keys(old):
                if key_to_idx.get(k) == hit:
                    del key_to_idx[k]
            kept[hit] = p
            for k in keys:
                key_to_idx[k] = hit
    stat = {
        "before": len(candidates),
        "after": len(kept),
        "removed": len(candidates) - len(kept),
        "duplicates": dup_log[:20],
    }
    return kept, stat


def _filter_incremental(candidates: list[dict], days: int,
                        existing_ids: set[str]) -> tuple[list[dict], dict]:
    """增量过滤：按 updated 日期 + Zotero 已有标识剔除老论文。

    分级降级，避免「近 N 天确实没有新论文」时日报空掉：
      级1 = N 天内且未入库 → 级2 = 放宽到 30 天且未入库 → 级3 = 只去重不限日期。
    """
    today = datetime.date.today()

    def fresh_enough(p: dict, window: int) -> bool:
        upd = _parse_updated_date(p.get("dates", ""))
        return upd is not None and (today - upd).days <= window

    def not_in_zotero(p: dict) -> bool:
        k = _source_key(p)
        return bool(k) and k not in existing_ids

    stat: dict = {}
    window = days
    filtered = [p for p in candidates
                if fresh_enough(p, window) and not_in_zotero(p)]
    if len(filtered) < 12:
        window = max(days, 30)
        filtered = [p for p in candidates
                    if fresh_enough(p, window) and not_in_zotero(p)]
    if len(filtered) < 12:
        window = 0   # 只去重，不限日期
        filtered = [p for p in candidates if not_in_zotero(p)]

    stat["window_days"] = window
    stat["kept"] = len(filtered)
    stat["dropped_in_zotero"] = sum(
        1 for p in candidates if not not_in_zotero(p))
    stat["relaxed"] = window != days
    return filtered, stat


# ── 主题子分类（2026-12-17：12:00 路也按研究主题归类，与早路对齐） ──
# 词表与 D:\05_Soft\HermesSci\radar\zotero_export.py 同步（加权打分，泛词降权避免误伤）。
# 内嵌而非跨目录 import：12:00 走 cmd.exe /c run_watch.bat，保持自包含、零新增依赖。
TOPIC_KEYWORDS = [
    ("小球藻-环境修复", [
        ("6ppdq", 3), ("norfloxacin", 3), ("sulfamethoxazole", 3),
        ("wastewater", 3), ("heavy metal", 3), ("环境修复", 3), ("废水", 3),
        ("污水处理", 3), ("抗生素", 2), ("degrad", 2), ("降解", 2),
        ("去除", 2), ("污染", 2), ("抗性", 2), ("remediation", 2),
        ("ecotoxic", 2), ("土壤", 2), ("重金属", 2), ("铜", 1), ("锌", 1),
    ]),
    ("小球藻-高值产物", [
        ("oil extraction", 3), ("enhanced oil", 3), ("lutein", 3),
        ("carotenoid", 3), ("叶黄素", 3), ("高值", 3), ("冰淇淋", 3),
        ("饼干", 3), ("食品", 2), ("饲料", 2), ("biomass", 2),
        ("生物质", 2), ("细胞壁", 2), ("cell wall", 2), ("protein content", 2),
        ("油脂", 2), ("脂质", 2), ("feed", 1), ("蛋白", 1),
    ]),
    ("小球藻-培养与机理", [
        ("crispr", 3), ("转录", 3), ("组学", 3), ("arabinosyl", 3),
        ("amc-2", 3), ("salinity", 2), ("盐度", 2), ("生理", 2),
        ("physiolog", 2), ("transcriptom", 2), ("metabolic reprogram", 2),
        ("photosynthe", 2), ("光照", 2), ("培养", 2), ("光生物反应器", 3),
        ("nutraceutical", 2), ("phytochemical", 2),
    ]),
    ("微藻-其他", [
        ("cyanobacteria", 3), ("microalgae", 3), ("microalgal", 3),
        ("蓝藻", 3), ("微藻", 3), ("gyrotactic", 3), ("algae", 2),
        ("fermentation pathways", 2), ("microalgal peptides", 3),
        ("algal metabolism", 3), ("algal", 2), ("微塑料", 2),
    ]),
    ("药物递送与细胞治疗", [
        ("lipid nanoparticle", 3), ("lnp", 3), ("mrna", 3), ("liposom", 3),
        ("antibody-drug", 3), ("adc", 2), ("drug delivery", 3), ("递送", 3),
        ("buccal", 3), ("car-t", 3), ("nk cell", 3), ("细胞治疗", 3),
        ("vaccine", 3), ("bispecific", 3), ("双抗", 3), ("nanoparticle", 2),
        ("抗体", 2), ("antibody", 2), ("免疫", 2), ("脂质体", 2),
    ]),
    ("AI与计算药学", [
        ("artificial intelligence", 3), ("deep learning", 3),
        ("machine learning", 3), ("人工智能", 3), ("深度学习", 3),
        ("机器学习", 3), ("binding site", 3), ("protein-compound", 3),
        ("genome-scale metabolic", 3), ("代谢模型", 3), ("computational", 2),
        ("in silico", 2), ("drug discovery", 2), ("药物发现", 2),
        ("prediction", 2), ("预测", 1),
    ]),
    ("蛋白与酶工程", [
        ("protein engineering", 3), ("蛋白工程", 3), ("elastin-like", 3),
        ("arabinosyltransferase", 3), ("protein scaffold", 3),
        ("protein therapeutics", 3), ("重组蛋白", 3),
        ("enzyme", 2), ("conjugate", 2), ("抗体偶联", 2), ("酶", 1),
    ]),
    ("微生物组与天然产物", [
        ("probiotic", 3), ("益生菌", 3), ("microbiome", 3), ("微生物组", 3),
        ("gut microbiota", 3), ("quorum sensing", 3), ("dark matter", 3),
        ("microbial natural product", 3), ("natural product", 2),
        ("microbial", 2), ("抗生素发现", 2),
    ]),
]
TOPIC_FALLBACK = "其他"   # 无命中兜底（上一轮已建此子分类）


def _classify_topic(title: str, abstract: str = "") -> str:
    """按标题+摘要加权打分归入一个研究主题；无命中归「其他」。

    与早路 zotero_export.classify 同权重，保证两路归类结果一致。
    """
    t = (title or "").lower()
    a = (abstract or "").lower()
    scores: dict = {}
    for name, kw_weights in TOPIC_KEYWORDS:
        score = 0
        for kw, w in kw_weights:
            if kw in t:
                score += w + 1      # 标题命中权重更高
            elif kw in a:
                score += w
        if score > 0:
            scores[name] = score
    if not scores:
        return TOPIC_FALLBACK
    return max(scores.items(), key=lambda kv: kv[1])[0]


def _pub_date_to_iso(date_val, year_val) -> str:
    """PubScholar 的 date 字段是 "2026" / "2026-09-10" / 空，统一成 YYYY-MM-DD。"""
    import re
    s = str(date_val or "").strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s):
        return s
    if re.fullmatch(r"\d{4}-\d{2}", s):
        return s + "-01"
    if re.fullmatch(r"\d{4}", s):
        return s + "-01-01"
    y = str(year_val or "").strip()
    if re.fullmatch(r"\d{4}", y):
        return y + "-01-01"
    return ""


def _pub_item_to_candidate(item: dict) -> dict | None:
    """一条 PubScholar 记录 → 现有候选同结构 dict；无 DOI/标题者返回 None。

    无 DOI 的条目无法被 Zotero add_by_identifier 入库（_source_to_identifier 只认
    doi:/pmid:/pmcid:），故在此过滤掉，不浪费评估预算。
    """
    import re
    doi = str(item.get("doi") or "").strip()
    title = re.sub(r"<[^>]+>", "", str(item.get("title") or "")).strip()
    if not doi or not title:
        return None
    abstract = re.sub(r"<[^>]+>", "", str(item.get("abstracts") or "")).strip()
    iso = _pub_date_to_iso(item.get("date"), item.get("year"))
    authors = item.get("authors") or item.get("author") or ""
    if isinstance(authors, list):
        authors = ", ".join(str(a) for a in authors)
    return {
        "title": title,
        "source": f"doi:{doi}",
        "authors": str(authors).strip(),
        "dates": f"created {iso}; updated {iso}" if iso else "",
        "abstract": abstract or "（无摘要）",
        "_query": f"pubscholar:{item.get('id', doi)}",
        "_source": "PubScholar",
        "doi": doi,
    }
