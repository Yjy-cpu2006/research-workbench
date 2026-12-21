# -*- coding: utf-8 -*-
"""harvest.py —— 多源文献采集 + PDF 下载 + 分类归档（支持补跑指定日期）。

用法：
  python harvest.py                          # 今天，近 7 天窗口
  python harvest.py --date 2026-12-09        # 补跑：以 12-09 为基准的近 7 天
  python harvest.py --date 2026-12-09 --window-days 3   # 补跑近 3 天
  python harvest.py --sources openalex,epmc,arxiv,deepxiv,pubscholar
  python harvest.py --keywords "Chlorella,synthetic biology"  # 临时覆盖关键词
  python harvest.py --dry-run                # 只检索去重，不下载不写盘

流程：
  关键词(radar.json, 单一事实来源) × 数据源 → 按发表日期过滤 → 去重
  → 与 Zotero 已有 DOI 去重 → OA PDF 下载 → 按 主题/YYYY 分类归档
  → 元数据卡片 + JSON 清单 + 状态文件

落盘：
  D:/OneDrive/Desktop/Workbuddy每日文献/<主题>/<YYYY>/<年份_标题>.pdf + .md
  D:/科研工作台/tasks_state/harvest_state.json
  D:/StudyLab/literature/logs/harvest_YYYYMMDD.log
"""
from __future__ import annotations
import argparse
import datetime as dt
import html
import json
import re
import sys
import time
import urllib.request
import ssl
from pathlib import Path

import harvest_sources as hs
import paths
import quality_gate as qg
import workbench_paths as wp

# 路径单一事实来源：workbench_paths 统一读 config.json 的 meta.bases
BASE = wp.WORKBENCH
STATE = BASE / "tasks_state" / "harvest_state.json"
DEST_ROOT = wp.DEST_ROOT
LOG_DIR = wp.LOG_DIR
RADAR_JSON = wp.RADAR_JSON
ZOTERO_INV = wp.STATE_ZOTERO_INV
REPORT_DIR = wp.REPORT_DIR

_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE
UA = "Mozilla/5.0 WorkBuddy-Harvest/1.0"


def log(msg: str):
    if sys.stdout:
        print(msg, flush=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lf = LOG_DIR / f"harvest_{dt.datetime.now():%Y%m%d}.log"
    with lf.open("a", encoding="utf-8") as f:
        f.write(msg + "\n")


def safe(s: str, n: int = 95) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s)
    return re.sub(r"\s+", " ", s).strip().strip(".")[:n]


def load_keywords(override: str | None) -> list[str]:
    if override:
        return [k.strip() for k in override.split(",") if k.strip()]
    cfg = json.loads(RADAR_JSON.read_text(encoding="utf-8"))
    return cfg.get("keywords", [])


def load_existing_dois() -> set[str]:
    """Zotero 已归档 DOI + 目标目录已有卡片 DOI + 当天 daily_watch 已评估标识（P2-4）。"""
    seen = set()
    if ZOTERO_INV.exists():
        for it in json.loads(ZOTERO_INV.read_text(encoding="utf-8")):
            if it.get("doi"):
                seen.add(it["doi"].strip().lower())
    for card in DEST_ROOT.rglob("*.md"):
        try:
            for line in card.read_text(encoding="utf-8", errors="ignore").splitlines()[:12]:
                m = re.search(r"DOI：(10\.\S+)", line)
                if m:
                    seen.add(m.group(1).strip().lower().rstrip(".,"))
        except OSError:
            pass
    # P2-4 前置去重：只消费当天的共享标识（19:00 daily_watch → 19:40 harvest），
    # 跨天文件忽略，避免旧候选长期抑制 harvest 的新召回。失败降级为空、不阻断。
    shared = STATE.parent / "shared_seen_ids.json"
    if shared.exists():
        try:
            d = json.loads(shared.read_text(encoding="utf-8"))
            if d.get("date") == dt.date.today().isoformat():
                for ident in d.get("ids", []):
                    if ident.startswith("doi:"):
                        seen.add(ident[4:].strip().lower())
            else:
                log(f"  共享检索标识为 {d.get('date')}（非当天），忽略（P2-4）")
        except Exception as e:
            log(f"  ⚠ 共享标识读取失败（不阻断）: {type(e).__name__}: {str(e)[:60]}")
    return seen


def dedup(papers: list[dict]) -> list[dict]:
    """按 DOI > PMID > PMCID > 归一标题 去重，保留信息最全的。"""
    groups: dict[str, dict] = {}
    for p in papers:
        key = ""
        if p.get("doi"):
            key = "doi:" + p["doi"]
        elif p.get("pmid"):
            key = "pmid:" + p["pmid"]
        elif p.get("pmcid"):
            key = "pmcid:" + p["pmcid"]
        else:
            key = "title:" + re.sub(r"\W+", "", p["title"].lower())[:80]
        if key not in groups:
            groups[key] = p
        else:
            # 保留有摘要/OA/DOI 更全的那条
            old = groups[key]
            score_new = sum([bool(p.get("abstract")), p.get("is_oa", False), bool(p.get("doi")), bool(p.get("pdf_url"))])
            score_old = sum([bool(old.get("abstract")), old.get("is_oa", False), bool(old.get("doi")), bool(old.get("pdf_url"))])
            if score_new > score_old:
                groups[key] = p
    return list(groups.values())


def relevance(p: dict, query: str) -> float:
    """标题+摘要与检索词的相关度得分（0..1）。

    统一走 quality_gate.relevance_hits（词组命中 + 字符 4-gram 重叠 +
    词干对齐三通道）。原先 harvest 自带的整词交集实现与质量关口口径
    不一致，导致同一批文献一道放行、一道拦截（实测 57 → 1）。
    """
    return qg.relevance_hits(p, query)


def in_window(p: dict, date_from: str, date_to: str) -> bool:
    d = p.get("date") or p.get("year", "")
    if not d:
        return False
    d = d[:10]
    return date_from <= d <= date_to


def _fetch_bytes(url: str, timeout: int = 45, retries: int = 2) -> tuple[bytes | None, str]:
    """下载 URL 内容，返回 (数据, 原因)。失败返回 (None, 原因)。

    带重试与退避：出版商站点（MDPI/Nature）常有瞬时 403 与 SSL 握手超时，
    单次失败就放弃会显著拉低成功率（实测单次 MDPI 失败率约 50%）。
    """
    last = ""
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA,
                                                     "Accept": "application/pdf,text/html;q=0.8,*/*;q=0.5"})
            with urllib.request.urlopen(req, timeout=timeout, context=_SSL) as r:
                return r.read(), ""
        except Exception as e:
            last = f"{type(e).__name__}: {str(e)[:60]}"
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
    return None, last


def norm_title(s: str) -> str:
    """标题归一化（用于续跑与去重比对）。"""
    return re.sub(r"[^a-z0-9一-鿿]+", "", (s or "").lower())[:80]


def _safe_path(p: dict) -> str:
    """建议归档目录（年份/方向），用于隔离说明里提示人工移回。"""
    topic = p["topics"][0] if p.get("topics") else "其他"
    year = (p.get("year") or "ND")[:4]
    return f"{year}/{topic}"


def _pdf_candidates(p: dict) -> list[str]:
    """构建 PDF 下载候选链（按成功率排序）：
    1) 源提供的 pdf_candidates（OpenAlex locations 含出版商 + 多机构仓库副本）
    2) PMC / Europe PMC 全文路径（按 PMCID）
    3) Unpaywall 解析出的 OA 直链（按 DOI）
    去重后返回。"""
    out: list[str] = []
    for u in list(p.get("pdf_candidates") or []) + [p.get("pdf_url", "")]:
        u = (u or "").strip()
        if u and u not in out:
            out.append(u)
    # Unpaywall 优先（它给出的是真正的 OA 直链，含出版商 + 多个机构仓库副本），
    # 排在 PMC 路径之前——实测 Unpaywall 命中率明显更高。
    if p.get("doi"):
        for u in hs.unpaywall_pdf_urls(p["doi"]):
            if u not in out:
                out.append(u)
    for u in hs.pmc_pdf_urls(p.get("pmcid", "")):
        if u not in out:
            out.append(u)
    return out


def download_pdf(p: dict, dest: Path, use_unpaywall: bool = True) -> tuple[bool, str]:
    """多级回退下载 OA PDF。

    返回 (True, 路径) 或 (False, 原因)。逐个候选尝试，只有拿到真正的
    PDF magic（%PDF）才算成功；landing page（HTML）会继续试下一个候选。
    """
    cands = _pdf_candidates(p) if use_unpaywall else [
        u for u in (list(p.get("pdf_candidates") or []) + [p.get("pdf_url", "")]) if u
    ]
    if not cands:
        return False, "无 PDF 直链（非 OA 或源未提供）"

    last_reason = "无候选直链"
    for idx, url in enumerate(cands[:8]):
        data, reason = _fetch_bytes(url)
        if data is None:
            last_reason = f"{reason}"
            continue
        if len(data) < 2048:
            last_reason = f"内容过小（{len(data)} 字节）"
            continue
        if not data[:4].startswith(b"%PDF"):
            last_reason = f"返回非 PDF（{len(data)} 字节，landing page）"
            continue
        dest.write_bytes(data)
        if idx == 0:
            return True, str(dest)
        return True, f"{dest}（第 {idx + 1} 条回退链命中）"
    return False, last_reason


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="补跑基准日期 YYYY-MM-DD（默认今天）")
    ap.add_argument("--window-days", type=int, default=7, help="检索窗口天数（默认 7）")
    ap.add_argument("--year-min", type=int, default=0,
                    help="发表年份下限（默认 0=按基准年往前推 2 年，即近三年；显式给值则按该值）")
    ap.add_argument("--sources", default="openalex,epmc,arxiv,deepxiv,pubscholar")
    ap.add_argument("--keywords", help="临时覆盖关键词（逗号分隔）")
    ap.add_argument("--relevance-min", type=int, default=2,
                    help="标题+摘要命中检索词词项下限（默认 2，过滤跑题）")
    ap.add_argument("--max-per-direction", type=int, default=12,
                    help="每个主题方向最多保留篇数（默认 12，控制总量）")
    ap.add_argument("--dry-run", action="store_true", help="只检索去重，不下载不写盘")
    ap.add_argument("--state", help="状态文件路径（默认 tasks_state/harvest_state.json）")
    ap.add_argument("--no-quality-gate", action="store_true",
                    help="跳过质量复核关口（默认开启：跑题条目隔离到 _隔离待核）")
    ap.add_argument("--resume", action="store_true",
                    help="断点续跑：读取上次状态文件，跳过已成功下载的条目，只补失败/新增")
    ap.add_argument("--no-unpaywall", action="store_true",
                    help="禁用 Unpaywall 回退（只用源提供的直链）")
    args = ap.parse_args()

    global STATE
    if args.state:
        STATE = Path(args.state)

    base_date = dt.date.fromisoformat(args.date) if args.date else dt.date.today()
    date_to = base_date.isoformat()
    date_from = (base_date - dt.timedelta(days=args.window_days)).isoformat()
    # 近三年年份下限：默认基准年往前推 2 年（含当年共 3 年）
    year_min = args.year_min if args.year_min > 0 else base_date.year - 2
    sources = [s.strip() for s in args.sources.split(",") if s.strip()]
    keywords = load_keywords(args.keywords)
    existing_dois = load_existing_dois()

    # 断点续跑：读取上次状态，构造「已完成」集合（DOI + 标题）
    done_dois: set[str] = set()
    done_titles: set[str] = set()
    if args.resume and STATE.exists():
        try:
            prev = json.loads(STATE.read_text(encoding="utf-8"))
            for pp in prev.get("papers", []):
                if pp.get("pdf_downloaded") or pp.get("fulltext_text"):
                    if pp.get("doi"):
                        done_dois.add(pp["doi"].strip().lower())
                    done_titles.add(norm_title(pp.get("title", "")))
            log(f"断点续跑：上次已完成 {len(done_dois)} 个 DOI / {len(done_titles)} 个标题，本次跳过")
        except Exception as e:
            log(f"断点续跑：读取上次状态失败（按全新跑处理）: {type(e).__name__}: {str(e)[:60]}")

    log("=" * 60)
    log(f"harvest 启动：基准 {date_to}，窗口 {date_from} ~ {date_to}（{args.window_days}天），年份下限 {year_min}（近三年，最新优先）")
    log(f"关键词 {len(keywords)} 个：{', '.join(keywords)}")
    log(f"数据源：{', '.join(sources)}")
    log(f"Zotero/目录已有 DOI {len(existing_dois)} 个（用于去重）")
    if args.dry_run:
        log("DRY-RUN：只检索去重，不下载不写盘")
    log("=" * 60)

    all_papers = []
    src_stat = {}
    for kw in keywords:
        for s in sources:
            fn = hs.SOURCES.get(s)
            if not fn:
                continue
            is_cn = s == "pubscholar"
            try:
                r = fn(kw, date_from, date_to) if not is_cn else fn(kw, 10)
            except Exception as e:
                log(f"  ✗ {s}/{kw[:20]}: {type(e).__name__}: {str(e)[:60]}")
                r = []
            src_stat[s] = src_stat.get(s, 0) + len(r)
            all_papers.extend(r)

    log(f"\n检索合计 {len(all_papers)} 条，各源：{src_stat}")

    # 日期窗口过滤（DeepXiv/arXiv 部分结果可能越界）
    filtered = [p for p in all_papers if in_window(p, date_from, date_to)]
    log(f"日期窗口过滤后 {len(filtered)} 条（{date_from} ~ {date_to}）")

    # 近三年年份硬门槛（元数据年份误标/越界一律挡掉）
    def year_ok(p):
        y = (p.get("year") or "")[:4]
        return y.isdigit() and int(y) >= year_min
    before_year = len(filtered)
    filtered = [p for p in filtered if year_ok(p)]
    if before_year != len(filtered):
        log(f"近三年年份过滤（≥{year_min}）：{before_year} → {len(filtered)} 条（剔除 {before_year - len(filtered)} 条老文献）")

    # 去重
    uniq = dedup(filtered)
    log(f"内部去重后 {len(uniq)} 条")

    # 与 Zotero 去重
    fresh = [p for p in uniq if not (p.get("doi") and p["doi"] in existing_dois)]
    dropped = len(uniq) - len(fresh)
    log(f"与 Zotero/目录去重：剔除 {dropped} 条，剩 {len(fresh)} 条新文献")

    # 相关性过滤：相关度得分（0..1）下限，过滤跑题结果
    # 阈值换算与 quality_gate.check 一致：relevance_min 词项 → 比例分数
    if args.relevance_min > 0:
        thresh = max(0.10, min(0.40, args.relevance_min / 9.0))
        rel_kept = []
        for p in fresh:
            score = max(relevance(p, kw) for kw in keywords)
            p["_rel"] = round(score, 3)
            if score >= thresh:
                rel_kept.append(p)
        log(f"相关性过滤（得分≥{thresh:.2f}，等价 ≥{args.relevance_min} 词项）：{len(fresh)} → {len(rel_kept)} 条")
        fresh = rel_kept

    # 方向硬门槛：标题+摘要必须命中至少一个方向的专属核心词，挡住物理/AI/数理论文
    gated = [p for p in fresh if hs.hard_gate_ok(p.get("title", "") + " " + p.get("abstract", ""))]
    dropped_gate = len(fresh) - len(gated)
    log(f"方向硬门槛过滤：剔除跑题 {dropped_gate} 条，剩 {len(gated)} 条")
    fresh = gated

    # 质量复核关口：三档判定
    #   True        → 归档
    #   "borderline" → 边界待核（相关但非核心），进 _隔离待核 交人工复核
    #   False       → 明确跑题，不归档
    quarantined = []
    if not args.no_quality_gate:
        kept = []
        n_border = 0
        for p in fresh:
            st, reason = qg.check(p, keywords, args.relevance_min)
            if st is True:
                kept.append(p)
            else:
                p["_reject_reason"] = reason
                p["_reject_kind"] = "边界待核" if st == "borderline" else "明确跑题"
                quarantined.append(p)
                if st == "borderline":
                    n_border += 1
        if quarantined:
            log(f"质量复核关口：隔离 {len(quarantined)} 条"
                f"（明确跑题 {len(quarantined) - n_border} / 边界待核 {n_border}）")
            for p in quarantined[:5]:
                log(f"    ⊘ [{p['_reject_kind']}] {p['title'][:44]} — {p['_reject_reason']}")
        fresh = kept
    else:
        log("质量复核关口：已按参数跳过")

    # 最新优先：年份降序 + 发表日期降序（先最新的，再近三年）
    fresh.sort(key=lambda p: ((p.get("year") or "")[:4], p.get("date") or p.get("year", "")), reverse=True)

    # 每方向上限（按主 topic 计数），控制总量
    if args.max_per_direction > 0:
        capped, per_topic = [], {}
        for p in fresh:
            t = p["topics"][0] if p.get("topics") else "其他"
            if per_topic.get(t, 0) >= args.max_per_direction:
                continue
            per_topic[t] = per_topic.get(t, 0) + 1
            capped.append(p)
        log(f"每方向上限 {args.max_per_direction}：{len(fresh)} → {len(capped)} 条 {per_topic}")
        fresh = capped

    # 断点续跑：跳过上次已完成的条目（PDF 或全文文本已拿到）
    if done_dois or done_titles:
        before = len(fresh)
        fresh = [p for p in fresh
                 if not ((p.get("doi") or "").strip().lower() in done_dois
                         or norm_title(p.get("title", "")) in done_titles)]
        log(f"断点续跑过滤：{before} → {len(fresh)} 条（跳过 {before - len(fresh)} 条已完成）")

    result = {
        "base_date": date_to, "window": [date_from, date_to], "window_days": args.window_days,
        "keywords": keywords, "sources": sources,
        "source_stat": src_stat, "raw": len(all_papers), "after_window": len(filtered),
        "after_dedup": len(uniq), "dropped_zotero": dropped, "fresh": len(fresh),
        "quarantined": len(quarantined),
        "papers": [],
    }

    # 隔离待核：跑题/质量不达标条目单独存放，附原因，人工复核后可移回
    if quarantined:
        qdir = DEST_ROOT / "_隔离待核" / date_to
        qdir.mkdir(parents=True, exist_ok=True)
        for p in quarantined:
            topic = p["topics"][0] if p.get("topics") else "其他"
            year = (p.get("year") or "ND")[:4]
            base = f"{year}_{safe(p['title'], 90)}"
            (qdir / (base + ".md")).write_text(
                f"# {p['title']}\n\n"
                f"> ⚠ 质量复核关口隔离（{p.get('_reject_kind', '待核')}）：{p['_reject_reason']}\n"
                f"> 人工确认后可移回 {_safe_path(p)} 目录。\n\n"
                f"- 作者：{', '.join(p.get('authors', [])[:5])}\n"
                f"- 发表日期：{p.get('date') or p.get('year', '')}\n"
                f"- DOI：{p.get('doi', '')}\n"
                f"- PMCID：{p.get('pmcid', '')}\n"
                f"- 数据源：{p['source']}\n"
                f"- 建议归档方向：{topic}\n"
                f"- 原文链接：{p.get('url', '')}\n\n"
                f"## 摘要\n\n{p.get('abstract', '')}\n",
                encoding="utf-8")
        log(f"隔离条目已写入 {qdir}")

    if args.dry_run:
        log("\n=== DRY-RUN 结果（前 15 篇）===")
        for p in fresh[:15]:
            log(f"  [{p['year']}] {p['source']:22} | {p['title'][:55]}")
            log(f"        DOI:{p['doi'][:38] or '-'} OA:{p['is_oa']} topics:{','.join(p['topics'])}")
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"\nDRY-RUN 清单写入 {STATE}")
        return

    # 下载 + 归档
    ok_pdf = fail_pdf = ok_text = 0
    log("\n=== 下载 PDF 并归档 ===")
    for p in fresh:
        topic = p["topics"][0] if p.get("topics") else "其他"
        year = (p.get("year") or "ND")[:4]
        base = f"{year}_{safe(p['title'], 90)}"
        # 年份优先目录：年/方向/；PDF 与卡片先按有全文判断落位
        topic_folder = DEST_ROOT / year / topic
        topic_folder.mkdir(parents=True, exist_ok=True)
        pdf_path = topic_folder / (base + ".pdf")

        dl_ok, dl_info = (("exists", "已存在") if pdf_path.exists()
                          else download_pdf(p, pdf_path, use_unpaywall=not args.no_unpaywall))
        if dl_ok is True:
            ok_pdf += 1
        elif dl_ok == "exists":
            pass
        else:
            fail_pdf += 1

        # PDF 拿不到时的兜底：PMC 全文 XML → 纯文本（至少让用户拿到可读全文）
        text_path = topic_folder / (base + ".fulltext.md")
        text_note = ""
        if dl_ok is not True and dl_ok != "exists" and p.get("pmcid"):
            xml = hs.pmc_fulltext_xml(p["pmcid"])
            body = hs.xml_to_text(xml)
            if len(body) > 800:
                text_path.write_text(
                    f"# {p['title']}\n\n"
                    f"> 本文为 PMC 开放获取全文（XML 转文本），原 PDF 未获取到。\n\n"
                    f"- PMCID：{p['pmcid']}\n- DOI：{p.get('doi','')}\n\n---\n\n{body}\n",
                    encoding="utf-8")
                ok_text += 1
                text_note = f"（已存 PMC 全文文本 {len(body)} 字）"

        # 无 PDF 的元数据卡片归到 _仅元数据无PDF，保持主目录清爽
        if dl_ok is True or dl_ok == "exists":
            card_folder = topic_folder
        elif text_path.exists():
            card_folder = topic_folder
        else:
            card_folder = topic_folder / "_仅元数据无PDF"
            card_folder.mkdir(parents=True, exist_ok=True)
        card_path = card_folder / (base + ".md")

        # 元数据卡片（无论 PDF 是否下到都写，保证可追溯）
        authors = ", ".join(p.get("authors", [])[:5])
        pdf_state = ("已下载 " + str(pdf_path) if dl_ok is True
                     else ("已存在" if dl_ok == "exists"
                           else ("未获取（" + dl_info + "）" + text_note if text_note
                                 else "未获取（" + dl_info + "）")))
        card_path.write_text(
            f"# {p['title']}\n\n"
            f"- 作者：{authors}\n"
            f"- 发表日期：{p.get('date') or p.get('year', '')}\n"
            f"- DOI：{p.get('doi', '')}\n"
            f"- PMID：{p.get('pmid', '')} ｜ PMCID：{p.get('pmcid', '')}\n"
            f"- 数据源：{p['source']}\n"
            f"- 主题方向：{', '.join(p.get('topics', []))}\n"
            f"- 原文链接：{p.get('url', '')}\n"
            f"- PDF：{pdf_state}\n"
            f"- 全文文本：{str(text_path) if text_path.exists() else '无'}\n\n"
            f"## 摘要\n\n{p.get('abstract', '')}\n",
            encoding="utf-8",
        )
        result["papers"].append({
            "title": p["title"], "doi": p.get("doi", ""), "date": p.get("date") or p.get("year", ""),
            "source": p["source"], "topics": p.get("topics", []), "is_oa": p.get("is_oa", False),
            "pdf_downloaded": dl_ok is True, "pdf_status": dl_info,
            "fulltext_text": str(text_path) if text_path.exists() else "",
            "card": str(card_path), "pdf": str(pdf_path) if dl_ok is True else "",
        })
        flag = "✓" if dl_ok is True else ("=" if dl_ok == "exists" else ("T" if text_path.exists() else "✗"))
        log(f"  {flag} [{p['year']}] {p['title'][:52]} → {dl_info if dl_ok is True else ('已存在' if dl_ok=='exists' else dl_info)}")

    result["pdf_ok"] = ok_pdf
    result["pdf_fail"] = fail_pdf
    result["fulltext_text_ok"] = ok_text
    STATE.parent.mkdir(parents=True, exist_ok=True)
    _payload = json.dumps(result, ensure_ascii=False, indent=2)
    STATE.write_text(_payload, encoding="utf-8")
    # 脚本内直接写带日期副本留痕，不依赖任务提示里「复制副本」这一步
    _dated = STATE.parent / f"harvest_state_{date_to}.json"
    _dated.write_text(_payload, encoding="utf-8")
    log(f"状态副本：{_dated}")

    log("\n" + "=" * 60)
    log(f"完成：新文献 {len(fresh)} 篇，PDF 下载成功 {ok_pdf} / 失败 {fail_pdf}")
    log(f"状态：{STATE}")
    log(f"归档：{DEST_ROOT}")
    log("=" * 60)


if __name__ == "__main__":
    main()
