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
import concurrent.futures
import datetime as dt
import html
import json
import re
import sys
import time
import ssl
from pathlib import Path

import harvest_http as hh
import harvest_sources as hs
import harvest_store as hstore
import manual_retrieval as mr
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

_SSL = ssl.create_default_context()   # 保持证书校验开启（与 harvest_http 一致）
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


def _fetch_bytes(url: str, timeout: float = 20.0, retries: int = 1,
                 policy: hh.HostPolicy | None = None,
                 max_bytes: int | None = None) -> tuple[bytes | None, str]:
    """下载 URL 内容，返回 (数据, 原因)；统一走 harvest_http 韧性层（P3-1）。"""
    try:
        kw = {} if max_bytes is None else {"max_bytes": max_bytes}
        data = hh.fetch(url, timeout=timeout, retries=retries, policy=policy,
                        accept="application/pdf,text/html;q=0.8,*/*;q=0.5", **kw)
        return data, ""
    except hh.FetchError as e:
        return None, e.reason
    except Exception as e:
        return None, f"{type(e).__name__}: {str(e)[:60]}"


def norm_title(s: str) -> str:
    """标题归一化（用于续跑与去重比对）。"""
    return re.sub(r"[^a-z0-9一-鿿]+", "", (s or "").lower())[:80]


def _safe_path(p: dict) -> str:
    """建议归档目录（年份/方向），用于隔离说明里提示人工移回。"""
    topic = p["topics"][0] if p.get("topics") else "其他"
    year = (p.get("year") or "ND")[:4]
    return f"{year}/{topic}"


def _pdf_candidates(p: dict, oa_hits: dict | None = None) -> list[str]:
    """构建 PDF 下载候选链（按成功率排序）：
    1) 历史成功命中的 URL（oa_hits，按 DOI 记忆；P3-2）
    2) 源提供的 pdf_candidates（OpenAlex locations 含出版商 + 多机构仓库副本）
    3) Unpaywall 解析出的 OA 直链（按 DOI）
    4) PMC / Europe PMC 全文路径（按 PMCID）
    去重后返回。"""
    out: list[str] = []
    doi = (p.get("doi") or "").strip().lower()
    hit = (oa_hits or {}).get(doi, "")
    if hit and hit.startswith("http"):
        out.append(hit)
    for u in list(p.get("pdf_candidates") or []) + [p.get("pdf_url", "")]:
        u = (u or "").strip()
        if u and u not in out:
            out.append(u)
    # Unpaywall 优先（实测命中率明显高于 PMC 路径）
    if doi:
        for u in hs.unpaywall_pdf_urls(doi):
            if u not in out:
                out.append(u)
    for u in hs.pmc_pdf_urls(p.get("pmcid", "")):
        if u not in out:
            out.append(u)
    return out


def download_pdf(p: dict, dest: Path, use_unpaywall: bool = True,
                 *, deadline: float = 90.0, policy: hh.HostPolicy | None = None,
                 oa_hits: dict | None = None,
                 max_bytes: int | None = None) -> tuple[bool, str]:
    """多级回退下载 OA PDF（带单篇预算、域名冷却、原子落盘）。

    返回 (True, 路径/命中链) 或 (False, 原因)。逐个候选尝试，只有拿到真正的
    %PDF- magic 才算成功；landing page（HTML）会继续试下一个候选。
    """
    started = time.monotonic()
    pol = policy or hh.POLICY
    cands = _pdf_candidates(p, oa_hits) if use_unpaywall else [
        u for u in (list(p.get("pdf_candidates") or []) + [p.get("pdf_url", "")]) if u
    ]
    if not cands:
        return False, "无 PDF 直链（非 OA 或源未提供）"

    last_reason = "无候选直链"
    for idx, url in enumerate(cands[:8]):
        remain = deadline - (time.monotonic() - started)
        if remain < 4:
            return False, "单篇下载预算耗尽（后续候选跳过）"
        host = hh.host_of(url)
        cooled = pol.is_open(host)
        if cooled:
            last_reason = f"域名冷却（{host}:{cooled}）"
            continue
        data, reason = _fetch_bytes(url, timeout=min(20.0, max(5.0, remain - 1)),
                                    retries=1, policy=pol, max_bytes=max_bytes)
        if data is None:
            last_reason = reason
            continue
        if not hh.is_pdf(data):
            last_reason = f"返回非 PDF（{len(data)} 字节，landing page）"
            continue
        hh.atomic_write(dest, data)
        doi = (p.get("doi") or "").strip().lower()
        if doi and oa_hits is not None:
            oa_hits[doi] = url
        if idx == 0:
            return True, str(dest)
        return True, f"{dest}（第 {idx + 1} 条回退链命中）"
    return False, last_reason


def _download_one(p: dict, topic_folder: Path, base: str, pdf_path: Path,
                  text_path: Path, *, use_unpaywall: bool, per_paper_timeout: float,
                  global_deadline: float, dl_started: float,
                  policy: hh.HostPolicy, oa_hits: dict,
                  max_bytes: int | None = None) -> tuple:
    """单篇下载 worker：PDF 多级回退 + PMC 全文 XML 兜底，受单篇与全局预算约束。

    返回 (dl_ok, dl_info, text_note, text_ok)。
    """
    t0 = time.monotonic()
    if pdf_path.exists():
        return "exists", "已存在", "", False
    elapsed = t0 - dl_started
    if elapsed >= global_deadline:
        return False, "整轮下载预算耗尽（预算跳过）", "", False
    paper_deadline = min(per_paper_timeout, max(5.0, global_deadline - elapsed))
    dl_ok, dl_info = download_pdf(p, pdf_path, use_unpaywall=use_unpaywall,
                                  deadline=paper_deadline, policy=policy, oa_hits=oa_hits,
                                  max_bytes=max_bytes)
    text_note = ""
    text_ok = False
    if dl_ok is not True and p.get("pmcid"):
        remain = paper_deadline - (time.monotonic() - t0)
        # 剩余预算足够才尝试 PMC 全文 XML 兜底
        if remain > 6:
            pmcid = p["pmcid"]
            num = pmcid[3:] if pmcid.upper().startswith("PMC") else pmcid
            if num.isdigit():
                url = f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&id={num}"
                try:
                    xml = hh.fetch(url, timeout=min(25.0, remain - 2), retries=0, policy=policy).decode("utf-8", "replace")
                    body = hs.xml_to_text(xml) if "<body" in xml else ""
                    if len(body) > 800:
                        hh.atomic_write(text_path, (
                            f"# {p['title']}\n\n"
                            f"> 本文为 PMC 开放获取全文（XML 转文本），原 PDF 未获取到。\n\n"
                            f"- PMCID：{pmcid}\n- DOI：{p.get('doi','')}\n\n---\n\n{body}\n"
                        ).encode("utf-8"))
                        text_ok = True
                        text_note = f"（已存 PMC 全文文本 {len(body)} 字）"
                except Exception as e:
                    dl_info = dl_info + f"；PMC全文兜底失败:{type(e).__name__}"
    return dl_ok, dl_info, text_note, text_ok


def _append_metrics(result: dict, state_path: Path) -> None:
    """P3-4：结构化遥测落盘 + 对比近 7 次的中位数回归预警（只预警，不阻断）。"""
    import statistics
    path = state_path.parent / "harvest_metrics.json"
    entry = {
        "run_id": result.get("run_id", ""),
        "base_date": result.get("base_date", ""),
        "total_duration_s": result.get("metrics", {}).get("total_duration_s", 0),
        "search_s": result.get("metrics", {}).get("search_s", 0),
        "filter_s": result.get("metrics", {}).get("filter_s", 0),
        "download_s": result.get("metrics", {}).get("download_duration_s", 0),
        "raw": result.get("raw", 0), "source_stat": result.get("source_stat", {}),
        "fresh": result.get("fresh", 0), "pdf_ok": result.get("pdf_ok", 0),
        "pdf_fail": result.get("pdf_fail", 0),
        "fulltext_text_ok": result.get("fulltext_text_ok", 0),
        "quarantined": result.get("quarantined", 0),
        "host_policy": result.get("metrics", {}).get("host_policy", {}),
    }
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        # 兼容 {"history":[...]} 与旧版裸列表，过滤非 dict，避免遍历 dict key 崩溃
        rows = raw.get("history", []) if isinstance(raw, dict) else raw
        hist = [h for h in rows if isinstance(h, dict)] if isinstance(rows, list) else []
    except Exception:
        hist = []
    hist = [h for h in hist if h.get("run_id") != entry["run_id"]]
    warns = []
    recent = [h for h in hist[-7:] if h.get("total_duration_s")]
    if len(recent) >= 3:
        med = statistics.median(h["total_duration_s"] for h in recent)
        if med > 0 and entry["total_duration_s"] > med * 2:
            warns.append(f"总耗时 {entry['total_duration_s']:.0f}s 超过近 7 次中位数 {med:.0f}s 的 2 倍")
        oa_hist = [h.get("source_stat", {}).get("openalex", 0) for h in recent
                   if h.get("source_stat", {}).get("openalex", 0) > 0]
        oa_now = entry["source_stat"].get("openalex", 0)
        if len(oa_hist) >= 3 and oa_now < statistics.median(oa_hist) * 0.5:
            warns.append(f"OpenAlex 命中 {oa_now} 低于近 7 次中位数 {statistics.median(oa_hist):.0f} 的一半")
    entry["regression_warnings"] = warns
    result["regression_warnings"] = warns
    hist.append(entry)
    cutoff = (dt.date.today() - dt.timedelta(days=90)).isoformat()
    hist = [h for h in hist if (h.get("base_date") or "") >= cutoff]
    hh.save_json_state(path, {"history": hist})
    for w in warns:
        log(f"  ⚠ 回归预警：{w}")


def load_quarantine_manifest(mpath: Path) -> list[dict]:
    """兼容 {"runs":[...]} 与旧版纯列表；过滤非 dict 元素，避免同日多轮写清单崩溃。"""
    try:
        raw = json.loads(mpath.read_text(encoding="utf-8")) if mpath.exists() else []
    except Exception:
        return []
    rows = raw.get("runs", []) if isinstance(raw, dict) else raw
    return [x for x in rows if isinstance(x, dict)] if isinstance(rows, list) else []


def build_search_meta(result: dict, source_calls: list[dict], started_at: str,
                      finished_at: str, dry_run: bool = False) -> dict:
    """P1-2：把一轮检索的各源命中与过滤链各关数字组装成可追溯快照。"""
    return {
        "run_id": result.get("run_id", ""),
        "base_date": result.get("base_date", ""),
        "window": result.get("window", []),
        "window_days": result.get("window_days"),
        "year_min": result.get("year_min"),
        "keywords": result.get("keywords", []),
        "sources": result.get("sources", []),
        "started_at": started_at, "finished_at": finished_at,
        "duration_s": result.get("metrics", {}).get("total_duration_s", 0),
        "dry_run": bool(dry_run),
        "source_stat": result.get("source_stat", {}),
        "source_calls": source_calls,
        "filter_stats": result.get("filter_stats", {}),
        "outcome": {
            "fresh": result.get("fresh", 0),
            "pdf_ok": result.get("pdf_ok", 0),
            "pdf_fail": result.get("pdf_fail", 0),
            "fulltext_text_ok": result.get("fulltext_text_ok", 0),
            "quarantined": result.get("quarantined", 0),
        },
        "regression_warnings": result.get("regression_warnings", []),
    }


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
    ap.add_argument("--download-budget", type=float, default=600.0,
                    help="整轮下载总预算秒数（默认 600；超时后剩余条目仅写元数据卡片）")
    ap.add_argument("--download-workers", type=int, default=4,
                    help="下载并发上限（默认 4，同域名由 HostPolicy 串行化）")
    ap.add_argument("--per-paper-timeout", type=float, default=90.0,
                    help="单篇下载预算秒数（默认 90，含 PDF 与 PMC 全文兜底）")
    args = ap.parse_args()

    global STATE
    if args.state:
        STATE = Path(args.state)

    # 全局共享的 HTTP 韧性策略：检索与下载共用同一套域名节奏与冷却状态（P3-1/P3-2）
    policy = hh.HostPolicy(STATE.parent / "domain_cooldown.json")
    hh.POLICY = policy
    # P1-1：SQLite 结构化状态库（失败自动降级，JSON 仍照常落盘）
    store = hstore.HarvestStore(STATE.parent / "harvest.sqlite3")
    store.init_db()
    db_hits = store.load_oa_hits() or {}
    oa_hits = {**hh.load_json_state(STATE.parent / "oa_hits.json", {}), **db_hits}
    if not db_hits and oa_hits:
        store.sync_oa_hits(oa_hits)
    run_started = time.monotonic()
    run_id = dt.datetime.now().strftime("%Y-%m-%dT%H:%M")
    started_at = dt.datetime.now().isoformat(timespec="seconds")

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
    store.start_run(run_id, base_date=date_to, window_from=date_from, window_to=date_to,
                    window_days=args.window_days, year_min=year_min, keywords=keywords,
                    sources=sources, started_at=started_at, dry_run=args.dry_run)

    all_papers = []
    src_stat = {}
    source_calls = []
    for kw in keywords:
        for s in sources:
            fn = hs.SOURCES.get(s)
            if not fn:
                continue
            is_cn = s == "pubscholar"
            err = ""
            try:
                r = fn(kw, date_from, date_to) if not is_cn else fn(kw, 10)
            except Exception as e:
                err = f"{type(e).__name__}: {str(e)[:60]}"
                log(f"  ✗ {s}/{kw[:20]}: {err}")
                r = []
            src_stat[s] = src_stat.get(s, 0) + len(r)
            source_calls.append({"source": s, "keyword": kw, "count": len(r), "error": err})
            all_papers.extend(r)
    store.add_source_calls(run_id, source_calls)

    search_s = round(time.monotonic() - run_started, 1)
    log(f"\n检索合计 {len(all_papers)} 条，各源：{src_stat}（检索耗时 {search_s}s）")

    # 日期窗口过滤（DeepXiv/arXiv 部分结果可能越界）
    before_window = len(all_papers)
    filtered = [p for p in all_papers if in_window(p, date_from, date_to)]
    after_window = len(filtered)
    log(f"日期窗口过滤后 {after_window} 条（{date_from} ~ {date_to}）")

    # 近三年年份硬门槛（元数据年份误标/越界一律挡掉）
    def year_ok(p):
        y = (p.get("year") or "")[:4]
        return y.isdigit() and int(y) >= year_min
    before_year = len(filtered)
    filtered = [p for p in filtered if year_ok(p)]
    after_year = len(filtered)
    if before_year != after_year:
        log(f"近三年年份过滤（≥{year_min}）：{before_year} → {after_year} 条（剔除 {before_year - after_year} 条老文献）")

    # 去重
    uniq = dedup(filtered)
    after_dedup = len(uniq)
    log(f"内部去重后 {after_dedup} 条")

    # 与 Zotero 去重
    fresh = [p for p in uniq if not (p.get("doi") and p["doi"] in existing_dois)]
    dropped = after_dedup - len(fresh)
    log(f"与 Zotero/目录去重：剔除 {dropped} 条，剩 {len(fresh)} 条新文献")
    after_zotero = len(fresh)

    # 相关性过滤：相关度得分（0..1）下限，过滤跑题结果
    # 阈值换算与 quality_gate.check 一致：relevance_min 词项 → 比例分数
    thresh = 0.0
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
    after_relevance = len(fresh)

    # 方向硬门槛：标题+摘要必须命中至少一个方向的专属核心词，挡住物理/AI/数理论文
    gated = [p for p in fresh if hs.hard_gate_ok(p.get("title", "") + " " + p.get("abstract", ""))]
    dropped_gate = len(fresh) - len(gated)
    log(f"方向硬门槛过滤：剔除跑题 {dropped_gate} 条，剩 {len(gated)} 条")
    fresh = gated
    after_gate = len(fresh)

    # 质量复核关口：三档判定
    #   True        → 归档
    #   "borderline" → 边界待核（相关但非核心），进 _隔离待核 交人工复核
    #   False       → 明确跑题，不归档
    quarantined = []
    n_border = 0
    if not args.no_quality_gate:
        kept = []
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
    n_offtopic = len(quarantined) - n_border

    # 最新优先：年份降序 + 发表日期降序（先最新的，再近三年）
    fresh.sort(key=lambda p: ((p.get("year") or "")[:4], p.get("date") or p.get("year", "")), reverse=True)

    # 每方向上限（按主 topic 计数），控制总量
    per_topic = {}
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
    after_cap = len(fresh)

    # P1-2 同源检索快照：过滤链各关数字，解释「为什么今天只入库 N 篇」
    filter_stats = {
        "raw": before_window,
        "after_window": after_window,
        "dropped_window": before_window - after_window,
        "after_year": after_year,
        "dropped_year": before_year - after_year,
        "after_dedup": after_dedup,
        "dropped_dedup": after_window - after_dedup,
        "after_zotero": after_zotero,
        "dropped_zotero": dropped,
        "after_relevance": after_relevance,
        "dropped_relevance": after_zotero - after_relevance,
        "relevance_threshold": round(thresh, 3),
        "after_gate": after_gate,
        # 剔除数 = 过滤前 − 过滤后。原写成 after_gate - after_relevance 会得到负数
        # （2026-12-25 实跑实测 -37），使快照不可解释。
        "dropped_gate": after_relevance - after_gate,
        "q_offtopic": n_offtopic,
        "q_borderline": n_border,
        "after_cap": after_cap,
        "dropped_cap": after_gate - n_offtopic - n_border - after_cap,
        "per_topic": per_topic,
    }
    store.update_filters(run_id, raw=before_window, after_window=after_window,
                         after_year=after_year, after_dedup=after_dedup,
                         dropped_zotero=dropped, after_relevance=after_relevance,
                         after_gate=after_gate, quarantined=len(quarantined),
                         q_offtopic=n_offtopic, q_borderline=n_border,
                         after_cap=after_cap, fresh=after_cap,
                         filter_stats_json=filter_stats, source_stat_json=src_stat)

    # 断点续跑：跳过上次已完成的条目（PDF 或全文文本已拿到）
    if done_dois or done_titles:
        before = len(fresh)
        fresh = [p for p in fresh
                 if not ((p.get("doi") or "").strip().lower() in done_dois
                         or norm_title(p.get("title", "")) in done_titles)]
        log(f"断点续跑过滤：{before} → {len(fresh)} 条（跳过 {before - len(fresh)} 条已完成）")

    filter_s = round(time.monotonic() - run_started, 1)
    result = {
        "run_id": run_id,
        "base_date": date_to, "window": [date_from, date_to], "window_days": args.window_days,
        "year_min": year_min,
        "keywords": keywords, "sources": sources,
        "source_stat": src_stat, "raw": len(all_papers), "after_window": len(filtered),
        "after_dedup": len(uniq), "dropped_zotero": dropped, "fresh": len(fresh),
        "quarantined": len(quarantined),
        "filter_stats": filter_stats,
        "papers": [],
    }

    # 隔离待核：跑题/质量不达标条目单独存放，附原因，人工复核后可移回
    # DRY-RUN 不向正式文献库写卡片（仅写状态文件）
    if quarantined and not args.dry_run:
        # P3-5：按 run_id 的 HHMM 分子目录，避免同日多轮隔离卡片混杂
        qdate_dir = DEST_ROOT / "_隔离待核" / date_to
        qdir = qdate_dir / run_id[11:16].replace(":", "")
        qdir.mkdir(parents=True, exist_ok=True)
        manifest = []
        for p in quarantined:
            topic = p["topics"][0] if p.get("topics") else "其他"
            year = (p.get("year") or "ND")[:4]
            base = f"{year}_{safe(p['title'], 90)}"
            card = qdir / (base + ".md")
            hh.atomic_write(card, (
                f"# {p['title']}\n\n"
                f"> ⚠ 质量复核关口隔离（{p.get('_reject_kind', '待核')}）：{p['_reject_reason']}\n"
                f"> run_id: {run_id} ｜ review_status: pending\n"
                f"> 人工确认后可移回 {_safe_path(p)} 目录。\n\n"
                f"- 作者：{', '.join(p.get('authors', [])[:5])}\n"
                f"- 发表日期：{p.get('date') or p.get('year', '')}\n"
                f"- DOI：{p.get('doi', '')}\n"
                f"- PMCID：{p.get('pmcid', '')}\n"
                f"- 数据源：{p['source']}\n"
                f"- 建议归档方向：{topic}\n"
                f"- 原文链接：{p.get('url', '')}\n\n"
                f"## 摘要\n\n{p.get('abstract', '')}\n"
            ).encode("utf-8"))
            manifest.append({"title": p["title"], "doi": p.get("doi", ""),
                             "kind": p.get("_reject_kind", ""), "reason": p.get("_reject_reason", ""),
                             "suggested_dir": _safe_path(p), "card": str(card)})
        mpath = qdate_dir / "quarantine_manifest.json"
        prev_m = [x for x in load_quarantine_manifest(mpath)
                  if x.get("run_id") != run_id]
        prev_m.append({"run_id": run_id, "at": run_id, "count": len(manifest), "items": manifest})
        hh.save_json_state(mpath, {"runs": prev_m})
        store.add_quarantine(run_id, manifest)
        log(f"隔离条目已写入 {qdir}")

    if args.dry_run:
        log("\n=== DRY-RUN 结果（前 15 篇）===")
        for p in fresh[:15]:
            log(f"  [{p['year']}] {p['source']:22} | {p['title'][:55]}")
            log(f"        DOI:{p['doi'][:38] or '-'} OA:{p['is_oa']} topics:{','.join(p['topics'])}")
        STATE.parent.mkdir(parents=True, exist_ok=True)
        STATE.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        finished_at = dt.datetime.now().isoformat(timespec="seconds")
        result["metrics"] = {"total_duration_s": round(time.monotonic() - run_started, 1)}
        store.finish_run(run_id, result=result, metrics=result["metrics"],
                         finished_at=finished_at, status="dry_run")
        hstore.append_search_meta(STATE.parent, build_search_meta(
            result, source_calls, started_at, finished_at, dry_run=True))
        log(f"\nDRY-RUN 清单写入 {STATE}")
        return

    # 下载 + 归档（P3-2：有界并发 + 全局预算 + 心跳 + 原子落盘）
    ok_pdf = fail_pdf = ok_text = 0
    download_rows: list[dict] = []
    log(f"\n=== 下载 PDF 并归档（并发 {args.download_workers}，单篇 {args.per_paper_timeout:.0f}s，总预算 {args.download_budget:.0f}s）===")
    dl_started = time.monotonic()
    jobs = []
    for p in fresh:
        topic = p["topics"][0] if p.get("topics") else "其他"
        year = (p.get("year") or "ND")[:4]
        base = f"{year}_{safe(p['title'], 90)}"
        # 年份优先目录：年/方向/；PDF 与卡片先按有全文判断落位
        topic_folder = DEST_ROOT / year / topic
        topic_folder.mkdir(parents=True, exist_ok=True)
        jobs.append((p, topic_folder, base, topic_folder / (base + ".pdf"),
                     topic_folder / (base + ".fulltext.md")))

    dl_outcomes: list[tuple | None] = [None] * len(jobs)
    dl_elapsed_ms = [0] * len(jobs)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.download_workers)) as ex:
        futs = {
            ex.submit(_download_one, p, folder, base, pdf_path, text_path,
                      use_unpaywall=not args.no_unpaywall,
                      per_paper_timeout=args.per_paper_timeout,
                      global_deadline=args.download_budget,
                      dl_started=dl_started, policy=policy, oa_hits=oa_hits): i
            for i, (p, folder, base, pdf_path, text_path) in enumerate(jobs)
        }
        done_n, last_beat = 0, dl_started
        for fut in concurrent.futures.as_completed(futs):
            i = futs[fut]
            try:
                dl_outcomes[i] = fut.result()
            except Exception as e:
                dl_outcomes[i] = (False, f"worker异常:{type(e).__name__}: {str(e)[:60]}", "", False)
            dl_elapsed_ms[i] = int((time.monotonic() - dl_started) * 1000)
            done_n += 1
            now = time.monotonic()
            if done_n % 5 == 0 or now - last_beat >= 120:
                log(f"  ⋯ 下载进度 {done_n}/{len(jobs)}，已用 {int(now - dl_started)}s，"
                    f"剩余预算 {int(max(0, args.download_budget - (now - dl_started)))}s")
                last_beat = now
    hh.save_json_state(STATE.parent / "oa_hits.json", oa_hits)
    policy.save_cooldowns()
    store.sync_oa_hits(oa_hits)
    dl_duration = round(time.monotonic() - dl_started, 1)

    for i, (p, topic_folder, base, pdf_path, text_path) in enumerate(jobs):
        dl_ok, dl_info, text_note, text_ok_flag = dl_outcomes[i] or (False, "未执行", "", False)
        if dl_ok is True:
            ok_pdf += 1
            dl_status = "pdf_ok"
        elif dl_ok == "exists":
            dl_status = "exists"
        else:
            fail_pdf += 1
            dl_status = "fulltext_text" if text_ok_flag else "failed"
        if text_ok_flag:
            ok_text += 1
        first_url = (p.get("pdf_candidates") or [p.get("pdf_url", "")])[0]
        download_rows.append({
            "doi": p.get("doi", ""), "host": hh.host_of(first_url),
            "status": dl_status, "reason": dl_info,
            "elapsed_ms": dl_elapsed_ms[i],
        })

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
        hh.atomic_write(card_path, (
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
            f"## 摘要\n\n{p.get('abstract', '')}\n"
        ).encode("utf-8"))
        result["papers"].append({
            "title": p["title"], "doi": p.get("doi", ""), "date": p.get("date") or p.get("year", ""),
            "source": p["source"], "topics": p.get("topics", []), "is_oa": p.get("is_oa", False),
            "pdf_downloaded": dl_ok is True, "pdf_status": dl_info,
            "fulltext_text": str(text_path) if text_path.exists() else "",
            "card": str(card_path), "pdf": str(pdf_path) if dl_ok is True else "",
            "archived_dir": f"{(p.get('year') or 'ND')[:4]}/{p['topics'][0] if p.get('topics') else '其他'}",
        })
        flag = "✓" if dl_ok is True else ("=" if dl_ok == "exists" else ("T" if text_path.exists() else "✗"))
        log(f"  {flag} [{p['year']}] {p['title'][:52]} → {dl_info if dl_ok is True else ('已存在' if dl_ok=='exists' else dl_info)}")

    result["pdf_ok"] = ok_pdf
    result["pdf_fail"] = fail_pdf
    result["fulltext_text_ok"] = ok_text
    result["metrics"] = {
        "search_s": search_s,
        "filter_s": filter_s,
        "download_duration_s": dl_duration,
        "total_duration_s": round(time.monotonic() - run_started, 1),
        "download_budget_s": args.download_budget,
        "download_workers": args.download_workers,
        "host_policy": policy.snapshot(),
        "cooldowns": policy.cooldowns,
    }
    finished_at = dt.datetime.now().isoformat(timespec="seconds")
    store.add_downloads(run_id, download_rows)
    store.finish_run(run_id, result=result, metrics=result["metrics"],
                     finished_at=finished_at, status="ok")
    _append_metrics(result, STATE)
    hstore.append_search_meta(STATE.parent, build_search_meta(
        result, source_calls, started_at, finished_at, dry_run=False))
    mr_path, mr_n = mr.write_list(REPORT_DIR, result, store=store, run_id=run_id)
    log(f"付费墙补下载清单：{mr_n} 篇 → {mr_path}")
    STATE.parent.mkdir(parents=True, exist_ok=True)
    _payload = json.dumps(result, ensure_ascii=False, indent=2)
    STATE.write_text(_payload, encoding="utf-8")
    # 脚本内直接写带日期副本留痕；若用 --state 指定自定义状态文件，副本跟随其文件名，
    # 避免测试/补跑覆盖当天正式状态副本
    _dated = STATE if STATE.name.startswith("harvest_state_") and STATE.name != "harvest_state.json" \
        else STATE.parent / f"harvest_state_{date_to}.json"
    _dated.write_text(_payload, encoding="utf-8")
    log(f"状态副本：{_dated}")

    log("\n" + "=" * 60)
    log(f"完成：新文献 {len(fresh)} 篇，PDF 下载成功 {ok_pdf} / 失败 {fail_pdf}")
    log(f"状态：{STATE}")
    log(f"归档：{DEST_ROOT}")
    log("=" * 60)


if __name__ == "__main__":
    main()
