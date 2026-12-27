#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""quality_gate.py —— 文献质量复核关口。

目的：把「跑题文献」拦在归档之前，替代人工逐条清理。
判定分三层（任一不通过即隔离，不进正式目录）：

  1. 硬门槛  —— 标题+摘要必须命中至少一个方向的核心专属词
                （挡住物理/AI/数理论文被通用词拉进来）
  2. 相关性  —— 标题+摘要命中检索词词项数 ≥ 阈值
  3. 主题一致 —— 判定方向与主分类不得矛盾；摘要过短（无实质信息）也判不通过

被拦下的条目写入 `_隔离待核/` 目录并附原因说明，不删除、可人工复核后移回。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import harvest_sources as hs

# 明显属于其它学科的信号词：出现即判跑题（物理/AI/数学/天文等）
OFFTOPIC_SIGNALS = [
    "conformal field", "renormalization group", "quantum computing", "quantum circuit",
    "lattice gauge", "parton distribution", "gravitational wave", "exoplanet",
    "stellar nucleosynthesis", "fairness in machine learning", "large language model",
    "reinforcement learning", "agent evaluation", "llm benchmark", "geostatistics",
    "covariate shift", "federated learning", "diffusion model", "text-to-image",
    "solid-state physics", "spin glass", "superconductor", "dark matter",
    "photonic crystal", "topological insulator", "semiconductor fabrication",
    # 2026-12-25 P3-3：12-24 隔离回放中「仅泛化词放行」的强物理/天文信号
    "relativistic", "cosmic-ray", "hadronic", "polaritonic",
    "quantum master equation", "molecular beam epitaxy", "symplectic kernel",
    # AI/ML 方法类信号：这些词本身不表示学科跑题，但当文献主体是
    # 用 AI 做别的学科时需拦下（如"用 CNN 预测作物病害"）
    "convolutional neural network", "deep learning", "machine learning model",
    "random forest", "support vector machine", "neural network", "deep neural",
    "transfer learning", "autoencoder", "transformer model", "bert model",
    "foundation model", "prompt engineering", "chatgpt", "large language model",
    "image recognition", "object detection", "computer vision",
    # AI 方法类具体表述
    "tokenization", "single-cell foundation model", "rank-based token",
    "foundation models", "pretrained model", "fine-tuning", "attention mechanism",
    # 新闻/活动/公告类（非论文）
    "international day", "annual conference", "call for papers", "editorial board",
    "university news", "press release", "opening ceremony", "anniversary",
]

# 新闻/活动/公告类：标题命中即判非论文（这些记录的正文常是会议流程）
NEWS_SIGNALS = {
    "international day", "annual conference", "call for papers", "editorial board",
    "university news", "press release", "opening ceremony", "anniversary",
    "conference proceedings", "workshop report", "seminar", "symposium",
}

# 标题级 AI 方法论文信号：标题主体是算法/模型方法 → 不是本方向的生物学文献
# （正文里提到 molecular biology 不改变这一点——这是 AI 方法论文用了生物学术语）
TITLE_AI_PATTERNS = [
    r"graph neural network", r"neural network[s]? for", r"deep learning",
    r"machine learning", r"transformer model", r"foundation model",
    r"tokenization", r"embedding[s]? for", r"attention mechanism",
    r"surrogate model", r"physics-informed neural", r"digital twin",
    r"large language model", r"llm", r"chatgpt", r"gpt-\d",
    r"single-cell analysis (workflow|pipeline|tool)",
]

# 明确的非目标学科领域词：出现在标题里即判跑题
TITLE_OFFTOPIC_DISCIPLINES = [
    "aviation", "aerospace", "aircraft", "aviation biofuel",
    "crop disease", "plant disease", "plant pathology", "citrus",
    "phytoplasma", "grapevine",
    "alzheimer", "alzheimer's", "parkinson", "neurodegenerative",
    "insomnia", "schizophrenia", "depression disorder",
    "neuroprotection", "cognitive decline", "microbiome of human gut in patients",
    "traditional medicine", "ayurveda", "unani medicine", "herbal medicine",
    "ayurvedic", "panchakarma", "erandamoola", "basti",
    "cosmetics", "nutraceutical", "food packaging",
    "civil engineering", "structural engineering", "transportation",
    "reproductive epidemiology", "educational", "teaching",
    "antidiabetic drug", "radiopharmaceutical",
]

# AI/ML 类弱信号：仅在未命中生物方向核心词时才作为跑题依据
AI_SIGNALS = {
    "convolutional neural network", "deep learning", "machine learning model",
    "random forest", "support vector machine", "neural network", "deep neural",
    "transfer learning", "autoencoder", "transformer model", "bert model",
    "foundation model", "prompt engineering", "chatgpt", "large language model",
    "image recognition", "object detection", "computer vision",
    "fairness in machine learning", "reinforcement learning", "llm benchmark",
    "federated learning", "diffusion model", "text-to-image",
}

# 这些词很泛，单独出现不足以说明与目标学科相关
WEAK_TERMS = {"cell", "cells", "protein", "genes", "gene", "analysis", "study",
              "effect", "effects", "method", "methods", "system", "systems",
              "research", "development", "application", "design", "production"}


def _terms(text: str) -> set[str]:
    return {t for t in re.split(r"[^a-z0-9一-鿿]+", (text or "").lower()) if len(t) > 2}


# 检索词里的泛化词：出现这些词不能作为「切题」的证据。
# 理由：Drosophila 免疫论文的摘要里也有 "molecular / biology / gene"，
# 若按整词命中，它会拿到高相关度而混进文献库（实测 rel=0.75）。
GENERIC_QUERY_TERMS = {
    "molecular", "biology", "biological", "gene", "genes", "genetic", "protein",
    "production", "research", "analysis", "study", "studies", "based", "using",
    "application", "applications", "development", "system", "systems", "cell",
    "cells", "drug", "pharmaceutical", "pharmacology", "compound", "compounds",
    "science", "scientific", "review", "recent", "advances", "overview",
    "mechanism", "mechanisms", "regulation", "expression", "activity",
    "microbial", "microorganisms", "microorganism", "microbes", "microbe",
    "natural", "products", "drug discovery", "delivery",
}

# 领域特异性锚点词：命中其一才算真正切题（按方向分组）
SPECIFIC_ANCHORS = {
    "小球藻与微藻": ["chlorella", "小球藻", "microalgae", "微藻", "algae", "algal",
                "cyanobacteria", "蓝藻", "spirulina", "arthrospira", "oleaginous",
                "scenedesmus", "desmodesmus", "tetraselmis", "phaeodactylum"],
    "合成生物学": ["synthetic biology", "合成生物学", "metabolic engineering", "代谢工程",
              "chassis", "cell factory", "genome editing", "gene circuit", "crispr",
              "biobricks", "systems biology", "directed evolution", "pathway engineering"],
    "微生物与生化药学": ["fermentation", "发酵", "natural product", "天然产物",
                  "biosynthesis", "biotransformation", "antibiotic", "抗生素",
                  "probiotic", "益生菌", "gut microbiota", "gut microbiome", "肠道菌群",
                  "actinomycete", "streptomyces", "bifidobacterium", "lactobacillus",
                  "secondary metabolite", "microbial fermentation", "bioprocess",
                  # 2026-12-21 补：发酵产物酶/菌株/耐药/抗菌肽——均为本方向核心对象
                  "nattokinase", "bacillus", "fermented", "antimicrobial peptide",
                  "drug resistance", "bioreactor", "bioactive compound", "bioactive compounds",
                  "microbial community", "metagenomic", "fibrinolytic"],
    "生物制药": ["biopharmaceutical", "生物制药", "drug delivery", "药物递送",
             "pharmacokinetic", "pharmacodynamic", "药代", "antibody", "抗体",
             "vaccine", "疫苗", "recombinant protein", "car-t", "cell therapy",
             "nanocarrier", "therapeutic protein", "biomanufactur", "insulin",
             "biopharmaceutical production", "cell culture", "cho cell",
             # 2026-12-21 补：药物质量分析与工艺建模——CMC/工艺放大相关
             "rp-hplc", "hplc", "stability-indicating", "chromatographic",
             "method validation", "dosage form", "perfusion", "perfusion culture",
             "process development", "exothermic", "reaction enthalp",
             # 2026-12-25 补：药物发现与药物分析机制词（回放 Q001/Q021 误伤修正）
             # 注意：「drug discovery」是学科核心对象，但作为裸词做锚点过宽——
             # 方法学论文常把它当枚举项列举（回放 Q036：生物 AI 基准榜单论文）。
             # 因此它不进裸词表，改走标题级锚点（TITLE_ANCHOR_PHRASES）。
             "mass spectrometry", "tandem mass spectrometry",
             "metabolite identification", "structure elucidation",
             "compound screening", "ligand binding affinity"],
    "生物学": ["molecular biology", "分子生物学", "gene regulation", "基因调控",
            "protein structure", "蛋白结构", "cell biology", "epigenetic",
            "chromatin", "non-coding rna", "transcriptome", "signal transduction",
            # 2026-12-25 补：细胞增殖/组织发育机制词（回放 Q023 误伤修正）
            "cell proliferation", "hair follicle", "epidermis", "epidermal",
            "hair cycle", "stem cell differentiation"],
}


# 标题级锚点：只在标题里出现才算「切题证据」。
# 「drug discovery」属药学学科核心对象，但它在摘要里常被当作枚举项列举
# （如生物 AI 基准榜单论文罗列 "pathology and drug discovery"），
# 裸词匹配会误放行方法学论文，因此限定为标题级信号。
TITLE_ANCHOR_PHRASES = [
    "drug discovery", "drug-discovery", "药物发现", "药物研发",
    "drug repurposing", "virtual screening",
]


def anchor_hits(text: str, title: str = "") -> list[str]:
    """命中的领域特异性锚点词（跨方向汇总）。

    title —— 论文标题；标题级锚点（TITLE_ANCHOR_PHRASES）只在标题里匹配。
    """
    t = (text or "").lower()
    out = []
    for words in SPECIFIC_ANCHORS.values():
        for w in words:
            if w.lower() in t:
                out.append(w)
                break
    tl = (title or "").lower()
    for w in TITLE_ANCHOR_PHRASES:
        if w.lower() in tl:
            out.append(w)
            break
    return out


def offtopic_hits(p: dict) -> list[str]:
    """命中的跑题学科信号词。

    强信号（物理/数学/天文）出现即判跑题；
    AI/ML 类弱信号只在「没有命中任何生物方向核心词」时才判跑题——
    因为用机器学习做药物发现本身是生物制药的合法研究方法。

    新闻/活动类信号同时查标题（这类记录的摘要往往是会议流程，
    正文里不一定含 "international day" 字样）。
    """
    title = ((p.get("title", "") or "")).lower()
    text = (title + " " + (p.get("abstract", "") or "")).lower()
    strong = [w for w in OFFTOPIC_SIGNALS if w not in AI_SIGNALS and w in text]
    if strong:
        return strong
    ai_hits = [w for w in AI_SIGNALS if w in text]
    if ai_hits and not hs.hard_gate_ok(text):
        return ai_hits
    # 新闻/活动类：标题命中即算（摘要常为空或会议流程）
    #   注意短语中间可能插词（"International DNA Day"），
    #   所以对多词短语用「词序近似」判断，而非整串包含。
    news = []
    for w in NEWS_SIGNALS:
        if w in title:
            news.append(w)
            continue
        parts = w.split()
        if len(parts) > 1:
            # 所有词都在标题里且顺序保持 → 视为命中
            pos = -1
            ok = True
            for part in parts:
                idx = title.find(part, pos + 1)
                if idx < 0:
                    ok = False
                    break
                pos = idx
            if ok:
                news.append(w)
    if news:
        return news

    # 标题级非目标学科：航空/作物病害/神经退行/传统医学等
    disc = [w for w in TITLE_OFFTOPIC_DISCIPLINES if w in title]
    # 锚点豁免：若正文命中领域特异性锚点，说明是「本方向 × 该学科」的交叉研究
    # （如「肠道菌群与帕金森」= 益生菌/gut microbiota 方向、「CHO 细胞培养 digital twin」
    # = 生物制药上游工艺），不应因标题里的学科词/AI 方法词被判明确跑题。
    # 与上文 AI_SIGNALS 的「弱信号只在未命中核心词时才否决」保持一致。
    domain_anchors = anchor_hits(text, title)
    # 教学/演示类（模拟数据、教学示例）即使出现领域词也不是研究文献，绝对否决
    hard_disc = [w for w in disc if w in ("educational", "teaching")]
    if hard_disc:
        return hard_disc
    if disc and not domain_anchors:
        return disc

    # 标题级 AI 方法论文：标题主体是算法/模型
    # 同样应用锚点豁免：用 AI 做本方向研究（质谱小分子注释、生物工艺数字孪生）是合法方法。
    # 2026-12-25 P3-3：若标题同时含本方向核心研究对象，视为「AI×本方向」交叉研究，
    # 不判明确跑题（如「Machine Learning and Bioactive Compound Detection」）。
    if not domain_anchors:
        bio_objects = ("bioactive compound", "natural product", "drug discovery",
                       "fermentation", "bioprocess", "metabolite", "microbiome",
                       "microalgae", "chlorella", "probiotic", "pharmacokinet",
                       "drug delivery", "therapeutic", "protein structure",
                       "cell culture", "biosynthesis", "antibiotic", "enzyme",
                       "peptide", "vaccine", "antibody")
        if any(w in title for w in bio_objects):
            return []
        for pat in TITLE_AI_PATTERNS:
            if re.search(pat, title):
                return [f"标题含AI方法:{pat}"]

    return []


def classify_by_gate(text: str) -> list[str]:
    """按硬门槛词表（HARD_GATE）判定主题方向。

    与 harvest_sources.classify 的旧 TOPIC_RULES 不同步——后者是分类词表，
    不含新增的方向核心词，用它会把切题文献判成「其他」。判定一律用本函数。
    """
    t = (text or "").lower()
    hits = [name for name, words in hs.HARD_GATE.items()
            if any(w.lower() in t for w in words)]
    return hits or ["其他"]


def relevance_hits(p: dict, query: str) -> float:
    """标题+摘要与检索词的相关度得分。

    原实现按整词交集计数，对短摘要/中文摘要过于苛刻（实测误杀 3/5 篇正常
    文献）。改为「精确词项命中 + 字符 4-gram 重叠」双通道：
      - 精确命中：标题/摘要里出现完整检索词词组（如 "chlorella vulgaris"）
      - n-gram 重叠：检索词与文献文本的字符 4-gram 交集占比（对语言/词序
        变化鲁棒，中英文都适用）
    返回一个 0..1 的相关度分数，阈值语义为「占检索词词项的比例」。
    """
    q_raw = (query or "").lower().strip()
    if not q_raw:
        return 0.0
    text = ((p.get("title", "") or "") + " " + (p.get("abstract", "") or "")).lower()
    if not text.strip():
        return 0.0

    # 通道 1：完整词组命中（最强信号）
    phrase_score = 0.0
    if q_raw in text:
        phrase_score = 1.0

    # 通道 2：字符 4-gram 重叠
    q_norm = re.sub(r"[^a-z0-9一-鿿]+", "", q_raw)
    t_norm = re.sub(r"[^a-z0-9一-鿿]+", " ", text)
    if len(q_norm) >= 4:
        q_grams = {q_norm[i:i + 4] for i in range(len(q_norm) - 3)}
        t_grams = set()
        for chunk in t_norm.split():
            c = re.sub(r"[^a-z0-9一-鿿]+", "", chunk)
            for i in range(max(0, len(c) - 3)):
                t_grams.add(c[i:i + 4])
        overlap = len(q_grams & t_grams) / len(q_grams) if q_grams else 0.0
    else:
        overlap = 0.0

    # 通道 3：词干对齐（复数/派生词）
    # 检索词 "microalgae cultivation" vs 摘要 "Microalgae-Derived Proteins"
    # 词形不同但语义一致，用轻量词干化（去复数 s/es、去常见派生后缀）对齐
    def _stem(w: str) -> str:
        w = w.lower()
        for suf in ("ies", "es", "s"):
            if len(w) > 4 and w.endswith(suf):
                return w[: -len(suf)] + ("y" if suf == "ies" else "")
        for suf in ("ation", "ing", "ed"):
            if len(w) > 6 and w.endswith(suf):
                return w[: -len(suf)]
        return w

    # 剔除泛化词：molecular/biology/gene/production 这类词在任何生科论文里
    # 都会出现，计入相关度会让跑题文献拿到高分
    q_words = [w for w in re.split(r"[^a-z0-9一-鿿]+", q_raw)
               if len(w) > 3 and w not in GENERIC_QUERY_TERMS]
    t_words = [w for w in re.split(r"[^a-z0-9一-鿿]+", text)
               if len(w) > 3 and w not in GENERIC_QUERY_TERMS]
    q_stems = {_stem(w) for w in q_words}
    t_stems = {_stem(w) for w in t_words}
    if q_stems:
        stem_ratio = len(q_stems & t_stems) / len(q_stems)
    else:
        # 检索词全被泛化词剔除 → 退回用完整词表
        q_stems = {_stem(w) for w in re.split(r"[^a-z0-9一-鿿]+", q_raw) if len(w) > 3}
        t_stems = {_stem(w) for w in re.split(r"[^a-z0-9一-鿿]+", text) if len(w) > 3}
        stem_ratio = (len(q_stems & t_stems) / len(q_stems)) if q_stems else 0.0

    return max(phrase_score, overlap, stem_ratio)


def check(p: dict, queries: list[str], relevance_min: int = 3) -> tuple:
    """对单篇文献做质量判定。返回 (状态, 原因)。

    状态三档：
      True            —— 明确通过，可直接归档
      "borderline"    —— 边界待核（相关但非核心），交人工复核
      False           —— 明确跑题，不归档

    queries  —— 本轮全部检索词（取最高分）
    relevance_min —— 相关度下限（0..1 的比例分数；默认按 3/6 词项折算）
    """
    title = p.get("title", "") or ""
    abstract = p.get("abstract", "") or ""
    text = title + " " + abstract

    # ---- 第 1 层：明确跑题的硬否决 ----

    # 1a) 跑题学科信号（物理/AI/新闻活动类）
    off = offtopic_hits(p)
    if off:
        return False, f"命中跑题学科信号：{'、'.join(off[:3])}"

    # 1b) 方向硬门槛：完全不属于 6 个方向
    if not hs.hard_gate_ok(text):
        return False, "未命中任何方向核心词（硬门槛不通过）"

    # ---- 第 2 层：相关性证据 ----
    best = 0.0
    if queries and relevance_min > 0:
        thresh = max(0.10, min(0.40, relevance_min / 9.0))
        best = max(relevance_hits(p, q) for q in queries)
        if best < thresh * 0.5:
            return False, f"相关性明显不足（得分 {best:.2f} << {thresh:.2f}）"

    # ---- 第 3 层：领域特异性锚点（决定「核心」还是「边缘」）----
    anchors = anchor_hits(text, title)
    has_anchor = bool(anchors)

    if not has_anchor:
        # 无锚点：只靠泛化词命中（molecular/biology/gene/production…）。
        # 这类文献要么是真跑题（果蝇免疫、失眠基因网络），要么是切题但
        # 用词不在词表里（胆固醇代谢、母乳外泌体）。
        # → 一律判「边界待核」，交人工复核，不静默丢弃也不静默入库。
        return "borderline", ("未命中领域特异性锚点词（仅泛化词命中，需人工确认）")

    # ---- 第 4 层：主题一致性 ----
    topics = classify_by_gate(text)
    if topics == ["其他"] and len(text) > 60:
        return "borderline", "主题方向无法判定（分类为其他，需人工确认）"

    # ---- 第 5 层：信息量 ----
    if queries and relevance_min > 0 and best < max(0.10, min(0.40, relevance_min / 9.0)):
        return "borderline", f"相关性偏弱（得分 {best:.2f}，需人工确认）"

    # 摘要过短：中文文献与部分 OA 期刊摘要常缺失，但标题高度切题时不误杀
    if len(abstract.strip()) < 60 and not p.get("doi"):
        if not (hs.hard_gate_ok(title) and len(title) >= 40):
            return "borderline", "摘要过短且无 DOI，信息量不足"

    return True, "通过"


def scan_archive(root: Path, relevance_min: int = 2) -> tuple[list[dict], int]:
    """批量复核已归档的文献（历史遗留跑题清理）。

    返回 (隔离清单, 扫描总数)。只读扫描，不移动文件——移动由调用方决定。
    """
    bad = []
    total = 0
    for card in Path(root).rglob("*.md"):
        if card.name.endswith(".fulltext.md"):
            continue
        try:
            text = card.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if not text.startswith("# "):
            continue
        total += 1
        title = text[2:].split("\n", 1)[0].strip()
        abstract = ""
        m = re.search(r"## 摘要\s*\n+(.+?)(?:\n##|\Z)", text, re.S)
        if m:
            abstract = m.group(1).strip()
        # 摘要可能为空（Zotero 迁移卡片与部分 OA 期刊都没有摘要段）
        # → 用标题 + 主题方向字段作为补充文本，避免误杀切题文献
        # [ \t] 而非 \s：\s 会越过换行，空字段会把下一行误读成值
        topic_field = ""
        mt = re.search(r"-\s*主题方向[：:][ \t]*(.+)", text)
        if mt:
            topic_field = mt.group(1).strip()
        if not abstract.strip() and topic_field and topic_field != "其他":
            abstract = topic_field
        judge_text = title + " " + abstract
        doi = ""
        md_ = re.search(r"-\s*DOI[：:][ \t]*(\S+)", text)
        if md_ and md_.group(1) not in ("-", "无", "None"):
            doi = md_.group(1)
        pmcid = ""
        mp_ = re.search(r"PMCID[：:][ \t]*(PMC\d+)", text)
        if mp_:
            pmcid = mp_.group(1)
        p = {"title": title, "abstract": abstract, "doi": doi, "pmcid": pmcid,
             "topics": classify_by_gate(judge_text)}
        st, reason = check(p, [], relevance_min=0)
        # 无摘要的老卡片（Zotero 迁移）若标题已高度切题，按标题单独复核一次，
        # 避免「摘要缺失」被误判为跑题。
        if st is not True and not abstract.strip() and hs.hard_gate_ok(title):
            p2 = dict(p)
            p2["abstract"] = title
            st2, reason2 = check(p2, [], relevance_min=0)
            if st2 is True:
                st, reason = True, "通过（仅据标题判定）"
        if st is not True:
            bad.append({"card": str(card), "title": title, "reason": reason,
                        "kind": "边界待核" if st == "borderline" else "明确跑题"})
    return bad, total


def review_decision(card: Path, decision: str, *, apply: bool = False,
                    ledger: Path | None = None) -> dict:
    """记录人工复核决定（owner 证据），必要时把卡片移回建议目录。

    decision: move_back（确认误判，移回年份/方向目录）| keep_quarantined（确认跑题）
    默认 dry-run：只返回将要执行的操作，不移动文件、不写账本；--apply 才落盘。
    """
    import datetime as _dt
    import json as _json
    text = Path(card).read_text(encoding="utf-8", errors="replace")
    title = text[2:].split("\n", 1)[0].strip() if text.startswith("# ") else Path(card).stem
    kind = "边界待核" if "边界待核" in text[:400] else "明确跑题"
    m = re.search(r"隔离（[^）]*）[：:]\s*(.+)", text)
    reason = m.group(1).strip() if m else ""
    mr = re.search(r"run_id[：:]\s*(\S+)", text)
    run_id = mr.group(1) if mr else ""
    ms = re.search(r"人工确认后可移回\s*(\S+?)\s*目录", text)
    suggested = ms.group(1) if ms else ""
    rec = {
        "at": _dt.datetime.now().isoformat(timespec="seconds"),
        "provenance": "owner", "decision": decision, "kind": kind,
        "reason": reason, "run_id": run_id, "title": title, "card": str(card),
        "suggested_dir": suggested, "applied": False,
    }
    if apply:
        ld = ledger or (_wp.STATE_DIR / "quarantine_review.jsonl")
        ld.parent.mkdir(parents=True, exist_ok=True)
        if decision == "move_back" and suggested:
            import workbench_paths as _wp2
            target_dir = _wp2.DEST_ROOT / suggested
            target_dir.mkdir(parents=True, exist_ok=True)
            target = target_dir / Path(card).name
            # 同一篇论文可能多天重复隔离（文件名相同）。直接 replace() 会覆盖
            # 先前已移回的卡片——内容通常等价，但会丢失「曾被复核」的痕迹。
            # 目标已存在时：内容一致则直接删除来源（视为已归档），不一致则
            # 加来源日期后缀保留两份，绝不静默覆盖。
            if target.exists():
                try:
                    same = target.read_text(encoding="utf-8").strip() == text.strip()
                except OSError:
                    same = False
                if same:
                    Path(card).unlink()
                    rec["moved_to"] = str(target)
                    rec["dedup"] = "目标已存在且内容一致，删除重复来源卡片"
                else:
                    stem, suf = Path(card).name, ""
                    if stem.endswith(".md"):
                        stem, suf = stem[:-3], ".md"
                    stamp = Path(card).parent.name.replace("-", "")
                    alt = target_dir / f"{stem}__{stamp}{suf}"
                    Path(card).replace(alt)
                    rec["moved_to"] = str(alt)
                    rec["dedup"] = "目标已存在但内容不同，保留为带日期后缀的副本"
            else:
                Path(card).replace(target)
                rec["moved_to"] = str(target)
            rec["applied"] = True
        # 账本写在移动之后：applied/dedup/moved_to 才是最终真实状态
        with ld.open("a", encoding="utf-8") as f:
            f.write(_json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def propose_rules(ledger: Path, out: Path, min_count: int = 3) -> dict:
    """从 owner 复核账本提取重复 ≥min_count 次的误判模式，生成候选规则供人确认。

    只写 proposals，不自动修改任何词表或生产规则（reality-gated promotion）。
    """
    import collections
    import json as _json
    counts = collections.Counter()
    samples = collections.defaultdict(list)
    if ledger.exists():
        for line in ledger.read_text(encoding="utf-8", errors="replace").splitlines():
            try:
                r = _json.loads(line)
            except Exception:
                continue
            if r.get("provenance") != "owner" or r.get("decision") != "move_back":
                continue
            key = str(r.get("reason") or "").split("：")[0][:60]
            if key:
                counts[key] += 1
                if len(samples[key]) < 5:
                    samples[key].append(r.get("title", ""))
    proposals = {k: {"count": v, "samples": samples[k]}
                 for k, v in counts.items() if v >= min_count}
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(_json.dumps({"min_count": min_count, "proposals": proposals},
                               ensure_ascii=False, indent=2), encoding="utf-8")
    return proposals


if __name__ == "__main__":
    import argparse
    import json
    import workbench_paths as _wp
    ap = argparse.ArgumentParser(description="文献质量复核关口")
    ap.add_argument("--scan-archive", action="store_true", help="批量复核已归档文献（只读）")
    ap.add_argument("--root", default="", help="文献库根目录（默认从 workbench_paths 取）")
    ap.add_argument("--apply", action="store_true", help="把复核不通过的移入 _隔离待核 目录")
    ap.add_argument("--relevance-min", type=int, default=2)
    ap.add_argument("--record-review", metavar="CARD", help="记录单张隔离卡片的人工复核决定")
    ap.add_argument("--decision", choices=["move_back", "keep_quarantined"],
                    help="配合 --record-review 使用：移回正式目录 / 确认跑题")
    ap.add_argument("--propose-rules", action="store_true", help="从复核账本生成候选规则（不自动改词表）")
    args = ap.parse_args()

    if args.record_review:
        if not args.decision:
            print("错误：--record-review 需同时给 --decision")
            sys.exit(1)
        rec = review_decision(Path(args.record_review), args.decision, apply=args.apply)
        print(json.dumps(rec, ensure_ascii=False, indent=2))
        sys.exit(0)

    if args.propose_rules:
        ld = _wp.STATE_DIR / "quarantine_review.jsonl"
        out = _wp.STATE_DIR / "rule_proposals.json"
        p = propose_rules(ld, out)
        print(f"候选规则 {len(p)} 条（需人工确认后才并入词表）→ {out}")
        for k, v in p.items():
            print(f"  ×{v['count']} {k}")
        sys.exit(0)

    if not args.scan_archive:
        print("用法：quality_gate.py --scan-archive [--apply] [--root DIR]")
        sys.exit(0)

    if args.root:
        root = Path(args.root)
    else:
        import workbench_paths as wp
        root = wp.DEST_ROOT

    bad, total = scan_archive(root, args.relevance_min)
    print(f"扫描 {total} 张卡片，复核不通过 {len(bad)} 篇")
    for b in bad:
        print(f"  ✗ {b['title'][:62]}")
        print(f"      原因：{b['reason']}")

    if args.apply and bad:
        moved = 0
        for b in bad:
            src = Path(b["card"])
            if not src.exists():
                continue
            dst_dir = src.parent.parent / "_隔离待核"
            dst_dir.mkdir(parents=True, exist_ok=True)
            dst = dst_dir / src.name
            try:
                src.replace(dst)
                moved += 1
            except OSError as e:
                print(f"  ! 移动失败 {src.name}: {e}")
        print(f"\n已移入 _隔离待核：{moved} 篇")
