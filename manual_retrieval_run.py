# -*- coding: utf-8 -*-
"""manual_retrieval_run.py —— 付费墙补下载清单执行器（P1-3 闭环）。

把 manual_retrieval_list.md 里的待补条目作为输入，复用 harvest.py 的合法 OA 回退链
（源直链 → oa_hits → Unpaywall → PMC）与 PMC 全文 XML 兜底，实际重试补下载：
  - 成功：按「年份/方向」落盘 PDF 或 .fulltext.md，回写对应元数据卡片与 SQLite 状态，
    下一次生成清单时该条目自动消失；
  - 失败：保留在清单里，不破解付费墙、不绕过机构登录。

用法：
    python manual_retrieval_run.py [--budget 420] [--workers 4] [--limit 100]
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import html as html_mod
import json
import re
import threading
import time
import urllib.parse
from contextlib import closing
from pathlib import Path

import harvest as hv
import harvest_http as hh
import harvest_store as hstore
import manual_retrieval as mr
import workbench_paths as wp


def _log(msg: str) -> None:
    print(msg, flush=True)


_OA_LOCK = threading.Lock()
_OA_LAST = [0.0]
_OA_MIN_INTERVAL = 0.45  # OpenAlex 匿名池串行节流，避免瞬时超时触发 30min 熔断


def _openalex_oa(doi: str, policy: hh.HostPolicy) -> tuple[list[str], str, str]:
    """按 DOI 查 OpenAlex 单篇接口，补齐 OA PDF 直链与 PMCID。

    不依赖 Unpaywall 联系邮箱；串行节流，返回 (urls, pmcid, status)。
    status: ok / cooldown / error / no_doi —— 用于区分「API 未查」与「真无 OA」。
    """
    doi = (doi or "").strip().lower()
    if not doi.startswith("10."):
        return [], "", "no_doi"
    host = "api.openalex.org"
    cooled = policy.is_open(host)
    if cooled:
        return [], "", "cooldown"
    url = "https://api.openalex.org/works/https://doi.org/" + urllib.parse.quote(doi, safe="")
    with _OA_LOCK:
        wait = _OA_MIN_INTERVAL - (time.monotonic() - _OA_LAST[0])
        if wait > 0:
            time.sleep(wait)
        _OA_LAST[0] = time.monotonic()
        try:
            raw = hh.fetch(url, timeout=15.0, retries=0, policy=policy)
        except hh.FetchError as e:
            return [], "", "cooldown" if str(e.reason).startswith("cooldown:") else "error"
        except Exception:
            return [], "", "error"
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        return [], "", "error"
    urls, pmcid = [], ""
    for loc in (data.get("locations") or []):
        if not loc.get("is_oa"):
            continue
        u = (loc.get("pdf_url") or "").strip()
        if u and u not in urls:
            urls.append(u)
        p = (loc.get("pmcid") or "").strip()
        if p and not pmcid:
            pmcid = p
    if not pmcid:
        ids = data.get("ids") or {}
        pmcid = (ids.get("pmcid") or "").rsplit("/", 1)[-1]
    return urls[:8], pmcid, "ok"


def _epmc_oa(doi: str, policy: hh.HostPolicy) -> tuple[list[str], str]:
    """备用 OA 发现：Europe PMC core 的 fullTextUrlList（不依赖邮箱）。"""
    doi = (doi or "").strip().lower()
    if not doi.startswith("10."):
        return [], ""
    host = "www.ebi.ac.uk"
    if policy.is_open(host):
        return [], ""
    q = urllib.parse.quote("DOI:" + doi)
    url = f"https://www.ebi.ac.uk/europepmc/webservices/rest/search?query={q}&format=json&resultType=core"
    try:
        data = json.loads(hh.fetch(url, timeout=12.0, retries=0, policy=policy).decode("utf-8", "replace"))
    except Exception:
        return [], ""
    rows = (data.get("resultList") or {}).get("result") or []
    if not rows:
        return [], ""
    r = rows[0]
    urls = []
    for item in (r.get("fullTextUrlList") or {}).get("fullTextUrl") or []:
        if item.get("availabilityCode") == "O" and item.get("documentStyle") == "pdf":
            u = (item.get("url") or "").strip()
            if u and u not in urls:
                urls.append(u)
    return urls[:4], (r.get("pmcid") or "").strip()


def _publisher_pdf_urls(doi: str, policy: hh.HostPolicy) -> list[str]:
    """已知公开 OA 出版商的正文 PDF 直链模板（只按开放前缀派生，仍经 %PDF magic 校验）。"""
    doi = (doi or "").strip().lower()
    if "/" not in doi:
        return []
    _, suffix = doi.split("/", 1)
    out: list[str] = []
    if doi.startswith("10.1038/"):
        out = [f"https://www.nature.com/articles/{suffix}.pdf",
               f"https://link.springer.com/content/pdf/{doi}.pdf"]
    elif doi.startswith(("10.1007/", "10.1186/")):
        out = [f"https://link.springer.com/content/pdf/{doi}.pdf"]
    elif doi.startswith("10.7717/"):
        m = re.match(r"peerj\.(\d+)", suffix)
        if m:
            out = [f"https://peerj.com/articles/{m.group(1)}.pdf"]
    return [u for u in out if u and not policy.is_open(hh.host_of(u))]


def _zenodo_pdf_urls(doi: str, policy: hh.HostPolicy) -> list[str]:
    """Zenodo 存储库 DOI：经官方 REST API 取公开 PDF 文件直链（仍经 %PDF magic 校验）。"""
    doi = (doi or "").strip().lower()
    m = re.fullmatch(r"10\.5281/zenodo\.(\d+)", doi)
    if not m:
        return []
    host = "zenodo.org"
    if policy.is_open(host):
        return []
    url = "https://zenodo.org/api/records/" + m.group(1)
    with _OA_LOCK:
        wait = 0.4 - (time.monotonic() - _OA_LAST[0])
        if wait > 0:
            time.sleep(wait)
        _OA_LAST[0] = time.monotonic()
        try:
            data = json.loads(hh.fetch(url, timeout=15.0, retries=0,
                                       policy=policy, accept="application/json").decode("utf-8", "replace"))
        except Exception:
            return []
    out = []
    for f in (data.get("files") or []):
        u = ((f.get("links") or {}).get("self") or "").strip()
        key = (f.get("key") or "").lower()
        if u.startswith("http") and (key.endswith(".pdf") or ".pdf" in u.lower()):
            if u not in out and not policy.is_open(hh.host_of(u)):
                out.append(u)
    return out[:3]


def _s2_oa_pdf(doi: str, policy: hh.HostPolicy) -> list[str]:
    """Semantic Scholar openAccessPdf 补位；结果仍须通过 %PDF magic 校验。"""
    doi = (doi or "").strip().lower()
    host = "api.semanticscholar.org"
    if not doi.startswith("10.") or policy.is_open(host):
        return []
    url = "https://api.semanticscholar.org/graph/v1/paper/DOI:" + urllib.parse.quote(doi, safe="") + "?fields=openAccessPdf"
    with _OA_LOCK:
        wait = 0.8 - (time.monotonic() - _OA_LAST[0])
        if wait > 0:
            time.sleep(wait)
        _OA_LAST[0] = time.monotonic()
        try:
            data = json.loads(hh.fetch(url, timeout=12.0, retries=0, policy=policy).decode("utf-8", "replace"))
        except Exception:
            return []
    u = ((data.get("openAccessPdf") or {}).get("url") or "").strip()
    return [u] if u.startswith("http") and not policy.is_open(hh.host_of(u)) else []


def _landing_pdf(url: str, policy: hh.HostPolicy) -> str:
    """从 HTML 落地页读取公开声明的 citation_pdf_url（不绕付费墙、不解析登录）。"""
    if not url or not url.startswith("http"):
        return ""
    host = hh.host_of(url)
    if not host or policy.is_open(host):
        return ""
    try:
        # MDPI 等文章页常 0.9~1.3MB，512KB 上限会整页丢弃 citation_pdf_url；
        # 公网偶发 DNS/连接抖动，允许重试 2 次（走统一韧性层退避）
        body = hh.fetch(url, timeout=15.0, retries=2, max_bytes=2 * 1024 * 1024,
                        policy=policy, accept="text/html;q=1.0,*/*;q=0.1").decode("utf-8", "replace")
    except Exception:
        return ""
    m = re.search(r"""<meta[^>]+name=["']citation_pdf_url["'][^>]+content=["']([^"']+)""", body, re.I)
    if not m:
        m = re.search(r"""<meta[^>]+content=["']([^"']+)["'][^>]+name=["']citation_pdf_url["']""", body, re.I)
    if not m:
        return ""
    u = html_mod.unescape(m.group(1)).strip()
    return u if u.startswith("http") else ""


def _make_paper(row: dict) -> dict:
    url = (row.get("url") or "").strip()
    doi = (row.get("doi") or "").strip()
    # write_list 渲染时会给无原文链接的条目补 https://doi.org/<DOI>，
    # 但 collect_rows 的 url 字段仍为空；这里同步补上，作为 landing 页解析入口。
    if not url and doi.startswith("10."):
        url = "https://doi.org/" + doi
    date = (row.get("date") or "")[:10]
    return {
        "title": row["title"],
        "doi": row.get("doi", ""),
        "pmcid": row.get("pmcid", ""),
        "date": date,
        "year": date[:4] or "ND",
        "topics": row.get("topics") or [],
        "url": url,
        "pdf_url": url,
        "pdf_candidates": [url] if url else [],
        "source": "补下载清单",
        "authors": [],
        "abstract": "",
    }


def _update_sqlite(conn, ident: str, *, pdf_ok: bool, text_ok: bool,
                   pdf_path: Path, text_path: Path, info: str) -> int:
    """把补下载结果回写近 7 天同标识的所有行（大小写不敏感匹配 ident）。"""
    status = "补下载成功" if pdf_ok else "PMC全文补下载成功"
    cur = conn.execute("""
        UPDATE papers SET pdf_downloaded=?, pdf_status=?, pdf_path=?, fulltext_text_path=?
        WHERE lower(ident)=lower(?)
    """, (1 if pdf_ok else 0, status,
          str(pdf_path) if pdf_ok else "",
          str(text_path) if text_ok else "",
          ident))
    conn.commit()
    return cur.rowcount


def _patch_card(card_path: str, *, pdf_ok: bool, text_ok: bool,
                pdf_path: Path, text_path: Path) -> bool:
    """只更新卡片中的 PDF / 全文文本两行，不移动、不删除卡片文件。"""
    if not card_path:
        return False
    p = Path(card_path)
    if not p.exists():
        return False
    try:
        lines = p.read_text(encoding="utf-8").splitlines()
    except Exception:
        return False
    changed = False
    for i, line in enumerate(lines):
        if line.startswith("- PDF："):
            lines[i] = ("- PDF：已下载 " + str(pdf_path) if pdf_ok
                        else "- PDF：未获取（PMC 全文文本已兜底）")
            changed = True
        elif line.startswith("- 全文文本：") and text_ok:
            lines[i] = "- 全文文本：" + str(text_path)
            changed = True
    if not changed:
        return False
    hh.atomic_write(p, ("\n".join(lines) + "\n").encode("utf-8"))
    return True


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--budget", type=float, default=420.0, help="整轮补下载预算秒数")
    ap.add_argument("--workers", type=int, default=4, help="并发下载数")
    ap.add_argument("--per-paper-timeout", type=float, default=45.0, help="单篇预算秒数")
    ap.add_argument("--limit", type=int, default=0, help="最多尝试条数（0=全部）")
    ap.add_argument("--max-mb", type=float, default=30.0,
                    help="单文件体积上限 MB（默认 30，与全局安全红线一致；仅按需显式放宽）")
    ap.add_argument("--only-dois", default="",
                    help="仅重试指定 DOI（逗号分隔），用于精准补跑、避免全量空转")
    args = ap.parse_args()
    max_bytes = int(args.max_mb * 1024 * 1024)

    started = time.monotonic()
    policy = hh.HostPolicy(wp.STATE_DIR / "domain_cooldown.json")
    hh.POLICY = policy
    store = hstore.HarvestStore(wp.STATE_DIR / "harvest.sqlite3")
    store.init_db()
    oa_hits = {**hh.load_json_state(wp.STATE_DIR / "oa_hits.json", {}),
               **(store.load_oa_hits() or {})}
    result = hh.load_json_state(wp.STATE_HARVEST, {})

    rows = mr.collect_rows(result, store, lookback_days=7)
    _log(f"补下载清单待补 {len(rows)} 条；开始合法 OA 重试（并发 {args.workers}，预算 {args.budget:.0f}s）")

    # 优先重试有 DOI、非域名冷却的条目，最大化本轮命中
    def _prio(r: dict) -> tuple:
        cooled = "域名冷却" in r.get("reason", "")
        return (0 if r.get("doi") and not cooled else 1,
                0 if r.get("doi") else 1,
                -(int((r.get("date") or "0000")[:4] or 0)))

    rows = sorted(rows, key=_prio)
    if args.only_dois.strip():
        wanted = {d.strip().lower() for d in args.only_dois.split(",") if d.strip()}
        rows = [r for r in rows if (r.get("doi") or "").strip().lower() in wanted]
    if args.limit > 0:
        rows = rows[:args.limit]

    stats = {"oa_ok": 0, "oa_cooldown": 0, "oa_error": 0,
             "epmc_hit": 0, "publisher_hit": 0, "zenodo_hit": 0,
             "s2_hit": 0, "landing_hit": 0}
    stats_lock = threading.Lock()

    def _work(row: dict) -> tuple:
        paper = _make_paper(row)
        doi = paper.get("doi", "")
        oa_urls, pmcid, oa_status = _openalex_oa(doi, policy)
        with stats_lock:
            stats["oa_" + oa_status if oa_status in ("ok", "cooldown", "error") else "oa_ok"] += 1
        if pmcid and not paper["pmcid"]:
            paper["pmcid"] = pmcid
        epmc_urls, pub_urls, zen_urls, s2_urls = [], [], [], []
        if not oa_urls:
            epmc_urls, epmc_pmcid = _epmc_oa(doi, policy)
            if epmc_urls:
                with stats_lock:
                    stats["epmc_hit"] += 1
            if epmc_pmcid and not paper["pmcid"]:
                paper["pmcid"] = epmc_pmcid
        pub_urls = _publisher_pdf_urls(doi, policy)
        if pub_urls:
            with stats_lock:
                stats["publisher_hit"] += 1
        zen_urls = _zenodo_pdf_urls(doi, policy)
        if zen_urls:
            with stats_lock:
                stats["zenodo_hit"] += 1
        if not oa_urls and not pub_urls and not zen_urls:
            s2_urls = _s2_oa_pdf(doi, policy)
            if s2_urls:
                with stats_lock:
                    stats["s2_hit"] += 1
        # 候选顺序：OpenAlex OA → Zenodo/EPMC/出版商公开模板 → S2 → 落地页解析 → 原候选
        cands: list[str] = []
        for u in oa_urls + zen_urls + epmc_urls + pub_urls + s2_urls + paper["pdf_candidates"]:
            u = (u or "").strip()
            if u and u not in cands:
                cands.append(u)
        # 仅对已知公开 OA 前缀或非 doi.org 的出版商落地页做探测：
        # 全量密集请求 https://doi.org/ 会被 DOI 解析服务 403 限流并冷却，
        # 反而把整张清单的失败原因覆盖成「doi.org 冷却」，掩盖真实付费墙边界。
        direct_pdf = [u for u in cands if u.lower().split("?")[0].endswith(".pdf")]
        doi_prefix = doi.split("/", 1)[0] if "/" in doi else ""
        if not direct_pdf and (doi_prefix == "10.3390" or
                               any(not lp.startswith("https://doi.org/")
                                   for lp in paper["pdf_candidates"][:3])):
            seen_hosts: set[str] = set()
            for lp in paper["pdf_candidates"][:3]:
                h = hh.host_of(lp)
                if not h or h in seen_hosts:
                    continue
                seen_hosts.add(h)
                got = _landing_pdf(lp, policy)
                if got and got not in cands:
                    cands.insert(0, got)
                    with stats_lock:
                        stats["landing_hit"] += 1
                    break
        # DOI 落地页（HTML）不占前 8 个下载候选位
        cands = [u for u in cands if not u.startswith("https://doi.org/")] + [
            u for u in cands if u.startswith("https://doi.org/")]
        paper["pdf_candidates"] = cands[:8]
        year = paper["year"]
        topic = paper["topics"][0] if paper["topics"] else "其他"
        folder = wp.DEST_ROOT / year / topic
        folder.mkdir(parents=True, exist_ok=True)
        base = f"{year}_{hv.safe(paper['title'], 90)}"
        pdf_path = folder / (base + ".pdf")
        text_path = folder / (base + ".fulltext.md")
        if pdf_path.exists() or text_path.exists():
            return row, "exists", "已存在", False, pdf_path, text_path
        dl_ok, dl_info, text_note, text_ok = hv._download_one(
            paper, folder, base, pdf_path, text_path,
            use_unpaywall=True, per_paper_timeout=args.per_paper_timeout,
            global_deadline=args.budget, dl_started=started,
            policy=policy, oa_hits=oa_hits, max_bytes=max_bytes)
        if oa_status == "cooldown" and dl_ok is not True and not text_ok:
            dl_info = "OA发现跳过(api.openalex.org冷却)；" + dl_info
        return row, dl_ok, dl_info + text_note, text_ok, pdf_path, text_path

    attempted = pdf_ok = text_ok = exists = 0
    successes: list[dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = [ex.submit(_work, r) for r in rows]
        for n, fut in enumerate(concurrent.futures.as_completed(futs), 1):
            try:
                row, dl_ok, info, t_ok, pdf_path, text_path = fut.result()
            except Exception as e:
                attempted += 1
                _log(f"  ✗ worker异常：{type(e).__name__}: {str(e)[:60]}")
                continue
            attempted += 1
            ident = mr._key(row)
            flag = "✓" if dl_ok is True else ("=" if dl_ok == "exists" else ("T" if t_ok else "✗"))
            if dl_ok is True:
                pdf_ok += 1
            elif dl_ok == "exists":
                exists += 1
            elif t_ok:
                text_ok += 1
            _log(f"  {flag} [{row.get('date','')[:4] or 'ND'}] {row['title'][:52]} → {info[:90]}")

            if dl_ok is True or t_ok:
                card_paths = []
                with closing(store._connect()) as conn:
                    card_paths = [r[0] for r in conn.execute(
                        "SELECT DISTINCT card_path FROM papers WHERE lower(ident)=lower(?) "
                        "AND card_path<>''", (ident,)).fetchall()]
                    updated = _update_sqlite(conn, ident, pdf_ok=(dl_ok is True),
                                             text_ok=t_ok, pdf_path=pdf_path,
                                             text_path=text_path, info=info)
                for cp in card_paths:
                    _patch_card(cp, pdf_ok=(dl_ok is True), text_ok=t_ok,
                                pdf_path=pdf_path, text_path=text_path)
                successes.append({"title": row["title"], "doi": row.get("doi", ""),
                                  "pdf": str(pdf_path) if dl_ok is True else "",
                                  "fulltext": str(text_path) if t_ok else "",
                                  "info": info[:120], "sqlite_rows": updated})
            if n % 10 == 0 or n == len(rows):
                _log(f"  ⋯ 补下载进度 {n}/{len(rows)}，已用 {int(time.monotonic()-started)}s")

    hh.save_json_state(wp.STATE_DIR / "oa_hits.json", oa_hits)
    policy.save_cooldowns()
    store.sync_oa_hits(oa_hits)

    # 重建补下载清单（已成功的条目自动消失）
    mr_path, mr_n = mr.write_list(wp.REPORT_DIR, result, store=store,
                                  run_id="补下载重试 " + dt.datetime.now().strftime("%Y-%m-%dT%H:%M"))
    state = {
        "run_at": dt.datetime.now().isoformat(timespec="seconds"),
        "attempted": attempted, "pdf_ok": pdf_ok, "fulltext_text_ok": text_ok,
        "already_exists": exists, "remaining": mr_n,
        "duration_s": round(time.monotonic() - started, 1),
        "oa_discovery": stats,
        "successes": successes,
    }
    hh.save_json_state(wp.STATE_DIR / "manual_retrieval_run.json", state)
    _log("\n" + "=" * 60)
    _log(f"OA发现：OpenAlex ok={stats['oa_ok']} / 冷却跳过={stats['oa_cooldown']} / "
         f"异常={stats['oa_error']}；EPMC补位={stats['epmc_hit']} / "
         f"出版商模板={stats['publisher_hit']} / Zenodo={stats['zenodo_hit']} / "
         f"S2补位={stats['s2_hit']} / 落地页解析={stats['landing_hit']}")
    _log(f"补下载完成：尝试 {attempted}，PDF 成功 {pdf_ok}，PMC 全文文本 {text_ok}，"
         f"已存在 {exists}，清单剩余 {mr_n} 篇")
    _log(f"清单：{mr_path}")
    _log(f"记录：{wp.STATE_DIR / 'manual_retrieval_run.json'}")
    _log("=" * 60)


if __name__ == "__main__":
    main()
