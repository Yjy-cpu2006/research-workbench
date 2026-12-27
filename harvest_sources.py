# -*- coding: utf-8 -*-
"""harvest_sources.py —— 五大学术数据源适配层（纯标准库，零第三方依赖）。

数据源：
  1. OpenAlex    https://api.openalex.org/works       （主源，期刊+预印本，覆盖广）
  2. Europe PMC  https://www.ebi.ac.uk/europepmc       （兜底，PubMed/PMC 期刊论文）
  3. arXiv       http://export.arxiv.org/api/query     （预印本，含 PDF 直链）
  4. DeepXiv     https://data.rag.ac.cn/arxiv/         （arXiv 语义检索，复用本机 token）
  5. PubScholar  https://pubscholar.cn/explore         （中科院公益平台，中文文献，Playwright）

统一返回 paper dict：
  {id, title, abstract, authors[list], year, date, doi, pmid, pmcid,
   source, url, pdf_url, pdf_candidates[list], is_oa, topics[list]}

每个 fetch_* 失败时返回 [] + 打印降级日志，绝不影响主流程。
"""
from __future__ import annotations
import configparser
import datetime as dt
import html
import json
import os
import re
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

try:  # 可选硬化：装了 defusedxml 就用它解析外部 XML
    from defusedxml.ElementTree import fromstring as _XML_FROMSTRING
except ImportError:  # 标准库兜底，调用处先拒绝 DTD
    _XML_FROMSTRING = None

import workbench_paths as _wp
import harvest_http as hh

_SSL_CTX = ssl.create_default_context()   # 保持证书校验开启
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) WorkBuddy-Harvest/1.0"

# 主题方向分类词表（用户指定的 6 个方向 + 其他）
TOPIC_RULES = {
    "小球藻与微藻": ["chlorella", "小球藻", "microalgae", "微藻", "algae", "algal",
                 "cyanobacteria", "蓝藻", "oleaginous", "lipid accumulation", "生物柴油"],
    "合成生物学": ["synthetic biology", "合成生物学", "metabolic engineering", "代谢工程",
              "chassis", "cell factory", "crispr", "genome editing", "基因编辑",
              "biobricks", "systems biology", "途径工程"],
    "微生物与生化药学": ["microbial", "微生物", "fermentation", "发酵", "natural product",
                  "天然产物", "biosynthesis", "生物合成", "antibiotic", "抗生素",
                  "biotransformation", "生物转化", "probiotic", "益生菌", "gut microbiota",
                  "肠道菌群", "biochemical pharmacy", "微生物组"],
    "生物制药": ["biopharmaceutical", "生物制药", "drug delivery", "药物递送",
             "pharmacokinetic", "药代", "antibody", "抗体", "vaccine", "疫苗",
             "recombinant protein", "重组蛋白", "cell culture", "细胞培养",
             "biomanufactur", "生物制造", "car-t", "细胞治疗"],
    "生物学": ["biology", "生物学", "molecular", "分子生物学", "gene regulation",
            "基因调控", "enzyme", "酶", "protein structure", "蛋白结构", "cell biology"],
}


def log(msg: str):
    if sys.stdout:
        print(msg, flush=True)


def clean(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", "", s)
    return re.sub(r"\s+", " ", s).strip()


def classify(text: str) -> list[str]:
    t = (text or "").lower()
    hits = [name for name, kws in TOPIC_RULES.items() if any(k.lower() in t for k in kws)]
    return hits or ["其他"]


# 每个方向的"硬门槛词"：必须命中至少 1 个才归入该方向。
# 目的：挡住通用词（cell/protein/engineering/modeling）把物理、AI、数理论文拉进来。
HARD_GATE = {
    "小球藻与微藻": ["chlorella", "小球藻", "microalga", "microalgae", "algae", "algal",
                "cyanobacteria", "蓝藻", "spirulina", "arthrospira", "chlorella",
                "微藻", "oleaginous", "biorefinery of algae", "phaeodactylum", "tetraselmis",
                "graesiella", "scenedesmus", "desmodesmus", "biohydrogen from algae",
                # 跨语言与同义词：西语/葡语文献常见（fotosintesis / bioreactor）
                "fotobiorreactor", "bioreactor", "fotosintesis", "esporas", "microalgas",
                "cultivo de microalgas", "biomasa algal", "bioquimica de algas"],
    "合成生物学": ["synthetic biolog", "合成生物学", "metabolic engineering", "代谢工程",
              "chassis cell", "cell factory", "genome editing", "gene circuit", "crispr",
              "gene edit", "biosynthesis pathway", "heterologous expression", "biobricks",
              "systems biology", "directed evolution", "pathway engineering", "metabolic control",
              # 跨语言
              "biologia sintética", "ingenieria metabolica"],
    "微生物与生化药学": ["microbial", "微生物", "fermentation", "发酵", "natural product", "天然产物",
                  "biosynthesis", "biotransformation", "antibiotic", "抗生素", "probiotic",
                  "益生菌", "gut microbiota", "gut microbiome", "肠道菌群", "actinomycete",
                  "streptomyces", "bifidobacterium", "lactobacillus", "secondary metabolite",
                  # 跨语言 + 遗漏词
                  "bioactive compound", "plant-based", "pharmaceutical microbiology",
                  "fermentacion", "micotelial", "micobiotica"],
    "生物制药": ["biopharmaceutical", "生物制药", "drug delivery", "drug-loaded", "药物递送",
             "pharmacokinetic", "pharmacodynamic", "药代", "antibody", "抗体",
             "vaccine", "疫苗", "recombinant protein", "car-t", "cell therapy",
             "nanocarrier", "nanoparticle drug", "therapeutic protein", "biomanufactur",
             "oral drug", "transdermal", "sustained-release",
             # 补：胰岛素类似物/脂化修饰、蛋白药物递送等具体技术词
             "insulin analog", "lipidated", "protein therapeutic", "therapeutic antibody",
             "peptide drug", "protein engineering", "drug formulation", "pharmaceutical",
             "nanostructured protein", "biomaterial", "insulin",
             # 2026-12-25 补：药物发现/药物分析机制词（回放 Q001/Q021 误伤修正）
             "drug discovery", "mass spectrometry", "tandem mass spectrometry",
             "metabolite identification", "structure elucidation",
             "compound screening", "ligand binding affinity"],
    "生物学": ["biology", "生物学", "molecular biology", "molecular mechanism",
            "molecular pathway", "分子生物学", "gene regulation",
            "基因调控", "enzyme", "酶", "protein structure", "蛋白结构", "cell biology",
            # 补：信号通路/转录组/多组学等通用生命科学词（不覆盖 AI/作物病害类跑题）
            "wnt signaling", "signal transduction", "transcriptome", "transcriptomic",
            "gene regulatory network", "epigenetic", "chromatin", "non-coding rna",
            "developmental biology", "neurodevelopment", "cellular automata",
            # 2026-12-25 补：细胞增殖/组织发育机制词（回放 Q023 误伤修正）
            "cell proliferation", "hair follicle", "epidermis", "epidermal",
            "hair cycle", "stem cell differentiation"],
}


def hard_gate_ok(text: str) -> bool:
    """标题+摘要必须命中至少一个方向的硬门槛词，否则判为跑题。"""
    t = (text or "").lower()
    for words in HARD_GATE.values():
        if any(w.lower() in t for w in words):
            return True
    return False


# 按源当日熔断标记：DeepXiv 连续 8 轮 0 命中、PubScholar 浏览器轮次超时，
# 首轮失败/空结果即停用该源当日剩余关键词，避免无效等待（P3-1）。
_DAILY_SKIP: dict[str, str] = {}
_DAILY_KEY = ""


def _reset_daily_flags_if_needed():
    global _DAILY_KEY, _DAILY_SKIP
    today = dt.date.today().isoformat()
    if _DAILY_KEY != today:
        _DAILY_KEY = today
        _DAILY_SKIP = {}


def _get(url: str, timeout: int = 40, retries: int = 3) -> bytes:
    """统一走 harvest_http：自适应限速 + Retry-After + 退避抖动 + 熔断。"""
    return hh.fetch(url, timeout=timeout, retries=max(0, retries - 1))


def _mk(title, abstract, authors, year, date, doi, pmid, pmcid, source, url, pdf_url, is_oa,
        pdf_candidates=None):
    title = clean(title)
    cands = []
    for u in [pdf_url] + list(pdf_candidates or []):
        u = (u or "").strip()
        if u and u not in cands:
            cands.append(u)
    # 年份以真实发表日期为准：Europe PMC 的 pubYear 可能是 2027 这类预印/在线优先
    # 未来年份，而 firstPublicationDate 是 2026-12-23；若直接按 pubYear 归档会
    # 生成不存在的「2027」目录（12-25 实测）。同时钳制不超过基准年。
    y = str(year or "")[:4]
    d = str(date or "")[:10]
    if len(d) >= 4 and d[:4].isdigit():
        y = d[:4]
    if y.isdigit() and int(y) > dt.date.today().year:
        y = str(dt.date.today().year)
    return {
        "id": (doi or pmid or pmcid or url or title).strip(),
        "title": title,
        "abstract": clean(abstract)[:1200],
        "authors": authors or [],
        "year": y,
        "date": d,
        "doi": (doi or "").strip().lower(),
        "pmid": str(pmid or "").strip(),
        "pmcid": str(pmcid or "").strip(),
        "source": source,
        "url": url or "",
        "pdf_url": cands[0] if cands else "",
        "pdf_candidates": cands,
        "is_oa": bool(is_oa),
        "topics": classify(title + " " + (abstract or "")),
    }


# ---------------- 1. OpenAlex ----------------
def fetch_openalex(query: str, date_from: str, date_to: str, limit: int = 25) -> list[dict]:
    out = []
    try:
        filt = []
        if date_from:
            filt.append("from_publication_date:" + date_from)
        if date_to:
            filt.append("to_publication_date:" + date_to)
        params = {
            "search": query, "per-page": str(limit),
            "mailto": hh._contact_email(),
            "select": ("id,doi,title,abstract_inverted_index,publication_date,authorships,"
                       "primary_location,open_access,ids,locations"),
        }
        if filt:
            params["filter"] = ",".join(filt)
        url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
        data = json.loads(_get(url, timeout=45))
        for w in data.get("results", []):
            inv = w.get("abstract_inverted_index") or {}
            abstract = _invert_abstract(inv)
            authors = [clean(a.get("author", {}).get("display_name", ""))
                       for a in (w.get("authorships") or [])[:5]]
            loc = w.get("primary_location") or {}
            src = (loc.get("source") or {}).get("display_name", "OpenAlex")
            oa = w.get("open_access") or {}
            ids = w.get("ids") or {}
            doi = (w.get("doi") or "").split("doi.org/")[-1]
            pmid = (ids.get("pmid") or "").split("/")[-1]
            pmcid = (ids.get("pmc") or "").split("/")[-1]
            # 收集所有可下载的 PDF 直链：open_access.oa_url + locations[].pdf_url
            # （locations 常含出版商 + 多个机构仓库副本，是全文获取成功率的关键）
            cands = []
            oa_url = oa.get("oa_url") or ""
            if oa_url:
                cands.append(oa_url)
            for loc in (w.get("locations") or []):
                pu = (loc.get("pdf_url") or "").strip()
                if pu and pu not in cands:
                    cands.append(pu)
            # 出版商 oa_url 常是 landing page（HTML），真正的 PDF 优先用 locations
            primary_pdf = next((c for c in cands if ".pdf" in c.lower()), cands[0] if cands else "")
            out.append(_mk(
                w.get("title"), abstract, authors,
                (w.get("publication_date") or "")[:4], w.get("publication_date"),
                doi, pmid, pmcid, "OpenAlex:" + src,
                w.get("doi") or w.get("id") or "",
                primary_pdf, oa.get("is_oa", False),
                cands,
            ))
        log(f"    OpenAlex[{query[:24]}] → {len(out)} 篇")
    except Exception as e:
        log(f"    ⚠ OpenAlex[{query[:24]}] 失败: {type(e).__name__}: {str(e)[:80]}")
    return out


def _invert_abstract(inv: dict) -> str:
    if not inv:
        return ""
    pos = {}
    for word, idxs in inv.items():
        for i in idxs:
            pos[i] = word
    return " ".join(pos[i] for i in sorted(pos))


# ---------------- 2. Europe PMC ----------------
def fetch_epmc(query: str, date_from: str, date_to: str, limit: int = 25) -> list[dict]:
    out = []
    try:
        q = query
        if date_from and date_to:
            q += f" AND FIRST_PDATE:[{date_from} TO {date_to}]"
        params = {
            "query": q, "format": "json", "pageSize": str(limit),
            "resultType": "core", "sort": "P_PDATE_D desc",
        }
        url = "https://www.ebi.ac.uk/europepmc/webservices/rest/search?" + urllib.parse.urlencode(params)
        data = json.loads(_get(url, timeout=45))
        for r in data.get("resultList", {}).get("result", []):
            authors = [clean((a.get("fullName") or "")) for a in (r.get("authorList", {}).get("author", []))[:5]]
            is_oa = r.get("isOpenAccess") == "Y"
            pmcid = r.get("pmcid") or ""
            pdf_url = ""
            if pmcid:
                pdf_url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextPDF"
            out.append(_mk(
                r.get("title"), r.get("abstractText"), authors,
                r.get("pubYear"), r.get("firstPublicationDate"),
                r.get("doi"), r.get("pmid"), pmcid,
                "EuropePMC:" + (r.get("journalTitle") or r.get("src") or "PMC"),
                f"https://europepmc.org/article/{r.get('src','MED')}/{r.get('id','')}",
                pdf_url, is_oa,
            ))
        log(f"    EPMC[{query[:24]}] → {len(out)} 篇")
    except Exception as e:
        log(f"    ⚠ EPMC[{query[:24]}] 失败: {type(e).__name__}: {str(e)[:80]}")
    return out


# ---------------- 3. arXiv ----------------
def fetch_arxiv(query: str, date_from: str, date_to: str, limit: int = 20) -> list[dict]:
    out = []
    try:
        # arXiv 用 submittedDate 范围；关键词按 OR，避免生物医学长查询 0 命中
        terms = [t for t in re.split(r"[\s+]+", query) if t]
        q = "+OR+".join("all:" + t for t in terms[:6])
        if date_from and date_to:
            a = date_from.replace("-", ""); b = date_to.replace("-", "")
            q += f"+AND+submittedDate:[{a}0000+TO+{b}2359]"
        url = f"http://export.arxiv.org/api/query?search_query={q}&start=0&max_results={limit}&sortBy=submittedDate&sortOrder=descending"
        raw = _get(url, timeout=45)
        # 解析的是外部响应（不可信）：优先 defusedxml；没有 defusedxml 时在解析前
        # 显式拒绝 DOCTYPE / ENTITY 声明，杜绝实体扩展
        if _XML_FROMSTRING is None:
            upper = raw[:65536].upper()
            if "<!DOCTYPE" in upper or "<!ENTITY" in upper:
                raise ValueError("arXiv 响应含 DTD/实体声明，已拒收")
            xml = ET.fromstring(raw)
        else:
            xml = _XML_FROMSTRING(raw)
        root = xml
        ns = {"a": "http://www.w3.org/2005/Atom"}
        for e in root.findall("a:entry", ns):
            title = e.findtext("a:title", "", ns)
            authors = [clean((a.findtext("a:name", "", ns))) for a in e.findall("a:author", ns)[:5]]
            published = e.findtext("a:published", "", ns)
            pdf_url = ""
            abs_url = ""
            for l in e.findall("a:link", ns):
                if l.get("title") == "pdf":
                    pdf_url = l.get("href", "")
                if l.get("rel") == "alternate":
                    abs_url = l.get("href", "")
            out.append(_mk(
                title, e.findtext("a:summary", "", ns), authors,
                published[:4], published[:10], "", "", "",
                "arXiv", abs_url, pdf_url, True,  # arXiv 预印本默认开放
            ))
        log(f"    arXiv[{query[:24]}] → {len(out)} 篇")
    except Exception as e:
        log(f"    ⚠ arXiv[{query[:24]}] 失败: {type(e).__name__}: {str(e)[:80]}")
    return out


# ---------------- 4. DeepXiv ----------------
def _load_deepxiv_token() -> str:
    t = (os.environ.get("DEEPXIV_TOKEN") or os.environ.get("API_TOKEN") or "").strip()
    if t:
        return t
    env_path = os.path.join(os.path.expanduser("~"), ".env")
    try:
        with open(env_path, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if line.strip().startswith("DEEPXIV_TOKEN="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    try:
        cp = configparser.ConfigParser()
        cp.read(str(_wp.SETTINGS_INI), encoding="utf-8")
        v = cp.get("deepxiv", "token", fallback="").strip()
        if v and not v.startswith("<"):
            return v
    except Exception:
        pass
    return ""


def fetch_deepxiv(query: str, date_from: str, date_to: str, limit: int = 15) -> list[dict]:
    out = []
    _reset_daily_flags_if_needed()
    if "deepxiv" in _DAILY_SKIP:
        return out
    token = _load_deepxiv_token()
    if not token:
        log("    ⚠ DeepXiv: 无 token，跳过")
        _DAILY_SKIP["deepxiv"] = "no_token"
        return out
    try:
        params = {"type": "retrieve", "query": query, "source": "arxiv",
                  "top_k": str(limit), "token": token}
        if date_from and date_to:
            params["date_search_type"] = "between"
            params["date_str"] = [date_from, date_to]
        url = "https://data.rag.ac.cn/arxiv/?" + urllib.parse.urlencode(params, doseq=True)
        data = json.loads(_get(url, timeout=90, retries=2))
        results = data.get("results", [])
        # 结构可能是 list[group] 或直接 list
        if isinstance(results, dict):
            results = [results]
        for grp in results:
            for p in (grp.get("papers") or []) if isinstance(grp, dict) else []:
                aid = p.get("arxiv_id") or ""
                out.append(_mk(
                    p.get("title"), p.get("abstract") or p.get("tldr"),
                    p.get("authors") or [], "", "",
                    "", "", "", "DeepXiv",
                    p.get("url") or (f"https://arxiv.org/abs/{aid}" if aid else ""),
                    "",
                    True,
                ))
        if not out:
            _DAILY_SKIP["deepxiv"] = "首轮 0 命中，当日停用剩余轮次"
            log("    ⚠ DeepXiv 首轮 0 命中，当日停用剩余轮次（P3-1）")
        else:
            log(f"    DeepXiv[{query[:24]}] → {len(out)} 篇")
    except Exception as e:
        _DAILY_SKIP["deepxiv"] = "首轮异常，当日停用剩余轮次"
        log(f"    ⚠ DeepXiv[{query[:24]}] 失败: {type(e).__name__}: {str(e)[:80]}；当日停用剩余轮次")
    return out


# ---------------- 5. PubScholar（中文，Playwright 无头）----------------
_PUBSCHOLAR_FAILS = 0


def fetch_pubscholar(query: str, limit: int = 10) -> list[dict]:
    """调用现有 daily_watch.py 里的 PubScholar 检索逻辑（若可用），否则降级。"""
    global _PUBSCHOLAR_FAILS
    out = []
    _reset_daily_flags_if_needed()
    if "pubscholar" in _DAILY_SKIP:
        return out
    try:
        import workbench_paths as _wp  # 本模块同目录的路径解析器
        sys.path.insert(0, str(_wp.BASE))
        import daily_watch as dw
        res = dw.run_pubscholar(keyword=query)
        papers = res.get("_candidates", []) if isinstance(res, dict) else (res or [])
        for p in papers[:limit]:
            doi = (p.get("doi") or p.get("source", "").replace("doi:", "") or "").strip()
            dates = p.get("dates", "")
            ym = re.search(r"(\d{4})-\d{2}-\d{2}", dates)
            year = ym.group(1)[:4] if ym else ""
            date = ym.group(0) if ym else ""
            authors = p.get("authors")
            if isinstance(authors, str):
                authors = [a.strip() for a in re.split(r"[,，、]", authors) if a.strip()]
            out.append(_mk(
                p.get("title"), p.get("abstract", ""), authors or [],
                year, date, doi, "", "", "PubScholar",
                p.get("url", "") or ("https://doi.org/" + doi if doi else ""),
                "", False,
            ))
        if out:
            _PUBSCHOLAR_FAILS = 0
        else:
            _PUBSCHOLAR_FAILS += 1
        log(f"    PubScholar[{query[:24]}] → {len(out)} 篇")
    except Exception as e:
        _PUBSCHOLAR_FAILS += 1
        log(f"    ⚠ PubScholar[{query[:24]}] 降级: {type(e).__name__}: {str(e)[:80]}")
    if _PUBSCHOLAR_FAILS >= 2:
        _DAILY_SKIP["pubscholar"] = "连续 2 轮异常，当日停用剩余轮次"
        log("    ⚠ PubScholar 连续 2 轮异常，当日停用剩余轮次（P3-1）")
    return out


# ---------------- 全文获取回退：Unpaywall ----------------
# Unpaywall 是开放 API（免费、仅需 email），返回每个 OA 位置的 PDF 直链。
# 注意：email 必须是非 example.com 的真实地址，否则服务端返回 422。
# R3：统一从 harvest_http 读取环境变量；未配置时直接跳过，避免必然 422 的无效请求。
UNPAYWALL_EMAIL = hh._contact_email()

_unpaywall_cache: dict[str, list[str]] = {}


def unpaywall_pdf_urls(doi: str, timeout: int = 25) -> list[str]:
    """按 DOI 查询 Unpaywall，返回可下载的 PDF 直链列表（失败返回 []）。"""
    doi = (doi or "").strip().lower()
    if not doi or not doi.startswith("10."):
        return []
    if doi in _unpaywall_cache:
        return _unpaywall_cache[doi]
    email = hh._contact_email()
    if not hh.has_real_contact_email():
        # 占位邮箱必被 Unpaywall 判 422；未配置真实邮箱时干净跳过
        _unpaywall_cache[doi] = []
        return []
    out: list[str] = []
    try:
        url = ("https://api.unpaywall.org/v2/" + urllib.parse.quote(doi)
               + "?email=" + urllib.parse.quote(email))
        data = json.loads(_get(url, timeout=timeout, retries=2).decode("utf-8", "replace"))
        locs = list(data.get("oa_locations") or [])
        best = data.get("best_oa_location")
        if best:
            locs.insert(0, best)
        for loc in locs:
            u = (loc.get("url_for_pdf") or "").strip()
            if u and u not in out:
                out.append(u)
        # 直链优先（含 .pdf / download / pdf 路径的排前面）——
        # Unpaywall 的 best 位置有时是 landing page，实际 PDF 在仓库副本里
        def _is_direct(u: str) -> bool:
            lu = u.lower()
            return (".pdf" in lu or "/download" in lu or "/pdf" in lu
                    or lu.endswith("/pdf"))
        out.sort(key=lambda u: 0 if _is_direct(u) else 1)
    except Exception as e:
        log(f"    ⚠ Unpaywall[{doi[:28]}] 失败: {type(e).__name__}: {str(e)[:60]}")
    _unpaywall_cache[doi] = out
    return out


def pmc_pdf_urls(pmcid: str) -> list[str]:
    """按 PMCID 给出 Europe PMC 的两条全文 PDF 路径。"""
    pmcid = (pmcid or "").strip()
    if not pmcid:
        return []
    return [
        f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextPDF",
        f"https://europepmc.org/api/fulltextRepo?pprId={pmcid}&type=FILE&fileName=EMS_{pmcid}.pdf",
    ]


def pmc_fulltext_xml(pmcid: str, timeout: int = 45) -> str:
    """按 PMCID 取 NCBI PMC 全文 XML（实测稳定，含完整正文）。

    用于 PDF 拿不到时的兜底：至少让用户拿到可读全文，而不是只有元数据。
    失败返回空字符串。
    """
    pmcid = (pmcid or "").strip()
    if not pmcid:
        return ""
    num = pmcid[3:] if pmcid.upper().startswith("PMC") else pmcid
    if not num.isdigit():
        return ""
    url = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&id={num}"
    try:
        data = _get(url, timeout=timeout, retries=2).decode("utf-8", "replace")
    except Exception as e:
        log(f"    ⚠ PMC 全文XML[{pmcid}] 失败: {type(e).__name__}: {str(e)[:60]}")
        return ""
    if "<body" not in data:
        return ""
    return data


def xml_to_text(xml: str) -> str:
    """把 PMC 全文 XML 转成可读纯文本（保留段落换行）。"""
    if not xml:
        return ""
    m = re.search(r"<body[^>]*>(.*?)</body>", xml, re.S)
    body = m.group(1) if m else xml
    body = re.sub(r"<(xref|table-wrap|fig)\b.*?</\1>", " ", body, flags=re.S)
    body = re.sub(r"<title[^>]*>(.*?)</title>", r"\n\n【\1】\n", body, flags=re.S)
    body = re.sub(r"</(p|title|sec|abstract|caption)\s*>", "\n\n", body)
    body = re.sub(r"<[^>]+>", "", body)
    body = html.unescape(body)
    body = re.sub(r"[ \t]+", " ", body)
    body = re.sub(r"\n{3,}", "\n\n", body)
    return body.strip()


SOURCES = {
    "openalex": fetch_openalex,
    "epmc": fetch_epmc,
    "arxiv": fetch_arxiv,
    "deepxiv": fetch_deepxiv,
    "pubscholar": fetch_pubscholar,
}
