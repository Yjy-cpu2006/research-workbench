"""daily_watch.py —— WorkBuddy 定时任务入口（每天 12:00 由 Windows 任务计划程序唤醒）。

两件事（对应用户选的 1+2）：
  1. 科研工作台健康监控：跑 workbench.py --check，掉线则记录
  2. 课题文献检索：读雷达 radar.json 的关键词，分批调 firebridge search 入库

关键词不写死，直接读 config.json meta.bases 展开后的 radar.json（单一事实来源，
雷达改词本任务自动跟上）。firebridge 未认证可用，零 API Key。

用法：
    python daily_watch.py [--dry-run]    # --dry-run 只体检不检索

落盘：
    <study>/literature/logs/daily_watch_YYYYMMDD.log   执行日志
    <repo>/tasks_state/daily_watch_state.json            最近一次状态（供看板读）
"""
from __future__ import annotations

import argparse
import datetime
import json
import subprocess
import sys
import time
from pathlib import Path

import paths

WORKBENCH = paths.BASE
WORKBENCH_PY = WORKBENCH / "workbench.py"
STATE_DIR = WORKBENCH / "tasks_state"
# Zotero 入库失败队列：MCP 不可用时把待入库条目持久化，次日补入，避免静默丢失。
PENDING_ZOTERO = STATE_DIR / "pending_zotero.json"
# P2-4 检索去重前置：daily_watch(19:00) 把当次候选标识导出，harvest(19:40) 只消费
# 当天文件，避免为同一批文献重复下载 PDF / 重复走网络检索。带日期防跨天误用。
SHARED_SEEN_IDS = STATE_DIR / "shared_seen_ids.json"


def _export_shared_seen_ids(candidates: list[dict]) -> None:
    """导出当次候选的 DOI/PMID 标识供 harvest 前置去重（只写当天，失败不阻断）。"""
    try:
        ids = set()
        for p in candidates:
            if p.get("doi"):
                ids.add("doi:" + str(p["doi"]).strip().lower().rstrip(".,"))
            if p.get("pmid"):
                ids.add("pmid:" + str(p["pmid"]).strip())
        SHARED_SEEN_IDS.write_text(json.dumps({
            "date": datetime.date.today().isoformat(),
            "count": len(ids),
            "ids": sorted(ids),
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        log(f"  ▸ 共享检索标识 {len(ids)} 个 → harvest 前置去重（P2-4）")
    except Exception as e:
        log(f"  ⚠ 共享标识导出失败（不阻断）: {type(e).__name__}: {str(e)[:80]}")


def _pending_load() -> list[dict]:
    """读待补入队列；文件损坏时返回空，不阻塞主流程。"""
    try:
        if not PENDING_ZOTERO.is_file():
            return []
        d = json.loads(PENDING_ZOTERO.read_text(encoding="utf-8"))
        return d.get("items", []) if isinstance(d, dict) else []
    except Exception:
        return []


def _pending_save(items: list[dict]) -> None:
    """写回待补入队列（保留最近 3 天，按 added 日期过滤）。"""
    import datetime as _dt
    cutoff = (_dt.date.today() - _dt.timedelta(days=3)).isoformat()
    keep = [it for it in items if (it.get("added") or "")[:10] >= cutoff]
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        PENDING_ZOTERO.write_text(
            json.dumps({"items": keep}, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except OSError as e:
        log(f"  ⚠ 失败队列写入失败: {str(e)[:80]}")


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


def _bases() -> dict:
    """读 config.json 的 meta.bases 作为本机路径来源（单一事实来源）。

    2026-12-07 路径脱敏：本机绝对路径全部进 config.json 的 meta.bases，
    环境变量可覆盖；这里只取展开后的值，不再在本文件里写死路径。
    2026-12-20 统一走 workbench_paths 模块，避免各脚本各写一套解析。
    """
    import workbench_paths as _wp
    return _wp.bases()


B = _bases()
LITERATURE = Path(B["study"]) / "literature"
INBOX = LITERATURE / "inbox"
REPORT_DIR = LITERATURE / "reports"
LOG_DIR = LITERATURE / "logs"
RADAR_JSON = Path(B["hermes"]) / "radar" / "radar.json"
VENV_PY = Path(B["study"]) / "venv" / "Scripts" / "python.exe"
WB_PY = Path(B["python314"]) / "python.exe"
ZOTERO_EXE = Path(B["zotero_sw"]) / "zotero.exe"
_ZOTERO_MCP_CALL = Path(B["workbuddy"]) / "mcp_call.py"

# 分批大小：未认证 firecrawl 串行调用，一批太多容易触发限流
BATCH = 6
# 近 3 年：滚动窗口（今天往前 3 年），下推 firecrawl 服务端过滤
WINDOW_YEARS = 3
TOP_LIMIT = 5
# 逐篇评估上限：12 关键词 × 6 条 = 72 候选，全评 ~30 分钟太重；
# 按关键词多样性截断（每词至多 EVAL_PER_KW 篇），覆盖全部课题方向
EVAL_PER_KW = 3
EVAL_MAX = 36
# 评估全局预算：litlib._post 单篇 HTTP 超时 600s，若 Ollama 换驻模型时
# 某篇卡满，36 篇可拖到 60min+。分片评估，超预算即停，日报注明已评 X/Y。
EVAL_BUDGET_S = 2400   # 40min
EVAL_CHUNK = 6         # 每段 6 篇，段间检查已用时间
# 评估模型标签：从 paper_eval.EVAL_MODEL 动态取（2026-12-21 从 gemma3:4b
# 切换到 openscience/qwen3-4b-nothink-ctx-20480，模型被删导致全 unsure）
EVAL_MODEL_LABEL = "qwen3-4b-nothink"
# 全文获取预算：多数论文非 OA 无 PMCID（数据源限制），偶有 EBI 500 会
# 退避 48s+超时 90s，单篇可卡 160s。设总预算防 5 篇全卡拖垮整轮。
FULLTEXT_BUDGET_S = 300  # 5min

# StudyLab 工具模块（paper_eval / paper_fetch）所在目录：
# paper_fetch 依赖 defusedxml，系统 Python 与 StudyLab venv 都已安装
sys.path.insert(0, str(LITERATURE / "scripts"))


def log(msg: str, *, quiet: bool = False) -> None:
    stamp = datetime.datetime.now().strftime("%H:%M:%S")
    line = f"[{stamp}] {msg}"
    # pythonw.exe（计划任务用）下 sys.stdout 是 None，print 会崩——
    # 只在有控制台时输出，日志始终写文件
    if not quiet and sys.stdout is not None:
        print(line, flush=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_file = LOG_DIR / f"daily_watch_{datetime.datetime.now():%Y%m%d}.log"
    with log_file.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def health_check() -> dict:
    """第 1 件事：工作台只读体检。workbench.py --check 只读路径不启动程序。"""
    log("▶ ① 工作台健康监控")
    try:
        proc = subprocess.run(
            [str(WB_PY), str(WORKBENCH_PY), "--check"],
            capture_output=True, text=True, timeout=180, encoding="utf-8",
        )
        out = proc.stdout
        # 匹配「结果: 43/43 可用」「结果: 40/43 可用」这类汇总行
        summary = ""
        for line in out.splitlines():
            if line.strip().startswith("结果:"):
                summary = line.strip()
                break
        total = ok_count = None
        if summary:
            # 形如 "结果: 43/43 可用"，抓出两个数
            digits = summary.replace("结果:", "").split("/")
            if len(digits) >= 1 and digits[0].strip().isdigit():
                ok_count = int(digits[0].strip())
            if len(digits) >= 2:
                part = digits[1].split()
                if part and part[0].isdigit():
                    total = int(part[0])
        # 以前 total is None 一律判 healthy——体检输出格式若变了（workbench 升级、
        # 报错文案改动），"未解析到汇总行"会静默冒充健康。现在：解析不到就
        # degraded，让人一眼看到体检坏了，而不是看板绿得不明不白。
        if not summary:
            log("  ⚠ 未解析到汇总行，判 degraded（体检输出格式可能已变）")
            status = "degraded"
        elif total is None or ok_count is None:
            log(f"  ⚠ 汇总行解析失败: {summary[:60]}，判 degraded")
            status = "degraded"
        else:
            status = "healthy" if ok_count == total else "degraded"
        log(f"  {summary or '未解析到汇总行'} → {status}")
        return {"status": status, "summary": summary, "ok": ok_count, "total": total}
    except Exception as e:
        log(f"  ✗ 体检失败: {e}")
        return {"status": "error", "summary": str(e), "ok": None, "total": None}


def load_keywords() -> list[str]:
    """第 2 件事的前置：从雷达读关键词，雷达改词自动跟上。"""
    cfg = json.loads(RADAR_JSON.read_text(encoding="utf-8"))
    kws = cfg.get("keywords", [])
    size = cfg.get("size_per_keyword", 4)
    log(f"▶ ② 课题文献检索：雷达关键词 {len(kws)} 个，每词 {size} 条")
    return kws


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


def _archive_report_if_exists(report_path: Path) -> None:
    """同日多路写同一份日报时，先把旧版归档为 <名>.HHMM.md 再写新版，
    避免 12:00 与 19:00 两路互相覆盖导致中午产出丢失。"""
    if not report_path.is_file():
        return
    try:
        stamp = datetime.datetime.fromtimestamp(
            report_path.stat().st_mtime).strftime("%H%M")
        archive = report_path.with_name(
            f"{report_path.stem}.{stamp}{report_path.suffix}")
        if archive.exists():
            # 同一分钟内重复写：加秒避免覆盖归档本身
            stamp = datetime.datetime.fromtimestamp(
                report_path.stat().st_mtime).strftime("%H%M%S")
            archive = report_path.with_name(
                f"{report_path.stem}.{stamp}{report_path.suffix}")
        report_path.replace(archive)
        log(f"  旧版日报已归档 → {archive.name}")
    except Exception as e:
        # 归档失败不阻断写新日报
        log(f"  ⚠ 日报归档失败（继续写新版）: {str(e)[:80]}")


def _write_report(top, judged_n: int, keeps_n: int, skips_n: int,
                  unsure_n: int, zotero: dict,
                  note: str | None = None) -> None:
    """写日报（思考型产物，每篇带判断依据与证据原文）。

    独立出来让 _eval_and_report 的每一条退出路径都能落盘，而不用把
    整段报告逻辑复制多份——日报是当天的唯一产出，必须落盘。
    note 用于在日报开头标注本次为何没有评估结果（捞空/崩了/模型离线）。
    """
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    report = [f"# 文献日报 · {today}", ""]
    # 入库状态横幅：把"今天有没有真正入库"放在日报最显眼处，避免静默失败被掩盖
    z_ok, z_failed, z_skipped = zotero.get("ok", 0), zotero.get("failed", 0), zotero.get("skipped", 0)
    if z_failed > 0:
        report += [
            f"> ⚠️ **入库异常**：成功 {z_ok} / 失败 {z_failed} / 跳过 {z_skipped}。"
            f"失败条目已写入失败队列，次日自动补入；请留意 Zotero MCP 状态。", ""]
    elif z_ok == 0 and z_skipped == 0:
        report += ["> ⚠️ **今日无入库**：成功 0 / 失败 0 / 跳过 0，请检查检索是否有 keep。", ""]
    else:
        report += [f"> ✅ **入库正常**：成功 {z_ok} / 失败 {z_failed} / 跳过 {z_skipped}。", ""]
    if note:
        report += [note, ""]
    report += [
              f"候选 {judged_n} 篇（近 3 年，雷达关键词）｜"
              f"keep={keeps_n} skip={skips_n} unsure={unsure_n}", "",
              f"评估模型 {EVAL_MODEL_LABEL}（本地 CPU，逐篇判断）；"
              "novelty 必须有摘要原文支撑，脑补一律标'摘要未涉及'。",
              f"Zotero 同步：成功 {zotero['ok']} / 失败 {zotero['failed']} / "
              f"跳过 {zotero['skipped']}（入库「文献雷达 > 日期」+ 主题子分类）", "",
              f"主题归类：{zotero.get('topics', 0)} 篇归入 9 个研究主题子分类"
              f"（小球藻环境/高值/机理、微藻、药物递送、AI、蛋白工程、微生物组、其他）", ""]
    for i, p in enumerate(top, 1):
        j = p.get("judgment", {}) if isinstance(p, dict) else {}
        report += [
            f"## {i}. {p.get('title', '无标题') if isinstance(p, dict) else str(p)}",
            f"- **来源**: {p.get('source', '无来源') if isinstance(p, dict) else ''} ｜ "
            f"**日期**: {_clean_dates(p.get('dates', '')) if isinstance(p, dict) else '未标注'}",
            f"- **判定**: {j.get('verdict', '?').upper()} ｜ "
            f"**耗时**: {j.get('elapsed_s', '?')}s",
            f"- **创新点**: {j.get('novelty', '—')}",
            f"- **证据原文**: {j.get('evidence', '—')}",
            f"- **短板**: {j.get('detractor', '—')}",
            f"- **理由**: {j.get('why', '—')}",
        ]
        ft = p.get("fulltext") or {} if isinstance(p, dict) else {}
        if isinstance(ft, dict) and ft.get("ok"):
            label = ("全文" if not ft.get("is_metadata_only") else "元数据")
            inbox_name = Path(ft["inbox_path"]).name if ft.get("inbox_path") else "无（元数据版无入库副本）"
            report.append(f"- **{label}**: `{ft['path']}`（{ft['chars']} 字符，"
                          f"入库副本 inbox/{inbox_name}）")
        else:
            report.append(f"- **全文**: 未获取（{ft.get('error', '未尝试') if isinstance(ft, dict) else '未尝试'}）")
        report.append("")
    if not top and not note:
        # 没传 note（正常流程但全部 skip）时给默认解释
        if judged_n == 0:
            report.append("今日无候选——检索未捞到文献。")
        else:
            report.append("今日无 keep/unsure 精选——候选全部为 skip 或评估失败。")
        report.append("")

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    report_path = REPORT_DIR / f"daily_watch_{today}.md"
    _archive_report_if_exists(report_path)
    report_path.write_text("\n".join(report), encoding="utf-8")
    log(f"  日报 → {report_path}")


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


def _append_rerun_hint(failed_kws: list[str]) -> None:
    """检索有批次失败且评估无精选时，在已落盘日报末尾追加补跑提示。

    _write_report 在评估前段已落盘（各退出路径都会写），失败关键词此时
    才知道——直接 append 到日报尾部，不用把报告逻辑再拆一遍。
    """
    if not failed_kws:
        return
    try:
        today = datetime.datetime.now().strftime("%Y-%m-%d")
        report_path = REPORT_DIR / f"daily_watch_{today}.md"
        if not report_path.is_file():
            return
        rerun = "lit search " + " ".join(failed_kws[:6])
        hint = (f"\n---\n**检索补跑**：以下关键词的批次失败，候选缺失，"
                f"择机手动补跑：\n\n```\n{rerun}"
                f"{'…' if len(failed_kws) > 6 else ''}\n```\n")
        with report_path.open("a", encoding="utf-8") as f:
            f.write(hint)
        log(f"  日报已追加补跑提示 → {report_path}")
    except Exception as e:
        log(f"  ⚠ 日报追加补跑提示失败: {e}")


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


def _eval_and_report(candidates: list[dict], top_limit: int = 3,
                     focus_chlorella: bool = False,
                     prefer_english: bool = False) -> dict:
    """逐篇评估 → 精选 → 写日报。这是「思考型」环节。

    每条退出路径都调 _write_report：任一环节崩了日报仍落盘，
    status 字段区分「没捞到 / 评估崩了 / 拉不起模型」三种情形。
    """
    _empty = {"ok": 0, "failed": 0, "skipped": 0, "notes": 0}
    if not candidates:
        log("  候选池为空，跳过评估")
        # 仍写一份空日报，让"今天没捞到东西"有记录可查，而不是静默无产出
        _write_report([], 0, 0, 0, 0, _empty,
                      note="今日无候选——检索未捞到文献。")
        return {"status": "skipped", "candidates": 0, "top": []}

    # 候选上限：按来源 query 分组、每组取前 EVAL_PER_KW 篇（保持课题覆盖）
    if len(candidates) > EVAL_MAX:
        log(f"  候选 {len(candidates)} 篇 > 上限 {EVAL_MAX}，按课题多样性截断")
        per_query: dict[str, list[dict]] = {}
        for p in candidates:
            per_query.setdefault(p.get("_query", "其他"), []).append(p)
        trimmed: list[dict] = []
        for q, lst in per_query.items():
            trimmed.extend(lst[:EVAL_PER_KW])
        candidates = trimmed[:EVAL_MAX]
        log(f"  截断后评估 {len(candidates)} 篇")

    sys.path.insert(0, str(LITERATURE / "scripts"))
    try:
        import paper_eval
    except Exception as e:
        log(f"  ✗ paper_eval 导入失败: {e}")
        _write_report([], len(candidates), 0, 0, 0, _empty,
                      note=f"评估未进行：paper_eval 导入失败（{str(e)[:80]}）。")
        return {"status": "error", "candidates": len(candidates), "top": []}

    if not _ensure_ollama():
        log("  ✗ Ollama 离线，评估跳过（候选已落 inbox，可手动 lit ingest）")
        _write_report([], len(candidates), 0, 0, 0, _empty,
                      note="评估未进行：Ollama 离线，候选已落 inbox，可手动 lit ingest。")
        return {"status": "ollama_offline", "candidates": len(candidates), "top": []}

    # _ensure_ollama 用 5s 窗口探测 + 最多 60s 拉起；litlib.ollama_alive 只试 3s。
    # Ollama 冷启动换驻模型的间隙，本侧探到在线、litlib 侧可能恰不可达——
    # 这时逐篇评估会被 litlib._post 的 600s HTTP 超时慢慢烤。再探一次，
    # 不可达就降级，不拿整轮评估时间赌换驻窗口。
    probe = getattr(getattr(paper_eval, "L", None), "ollama_alive", None)
    if probe is not None and not probe():
        log("  ⚠ Ollama 在线但 litlib 探测失败（可能正在换驻模型），评估跳过")
        _write_report([], len(candidates), 0, 0, 0, _empty,
                      note="评估未进行：Ollama 正在换驻模型，候选已落 inbox，可稍后手动 lit ingest。")
        return {"status": "ollama_offline", "candidates": len(candidates), "top": []}

    log(f"  ▸ 逐篇评估 {len(candidates)} 篇（{EVAL_MODEL_LABEL}，约 {len(candidates) * 25}s，预算 {EVAL_BUDGET_S}s）")
    judged: list[dict] = []
    eval_truncated = False
    t_eval = time.time()
    try:
        # 分片评估：每段 EVAL_CHUNK 篇，段间检查全局预算。
        # 不侵入 paper_eval——超预算在此侧截断，已评部分照常进精选与日报。
        for i in range(0, len(candidates), EVAL_CHUNK):
            chunk = candidates[i:i + EVAL_CHUNK]
            judged += paper_eval.eval_batch(chunk,
                                            log_fn=lambda m: log(m, quiet=True))
            if time.time() - t_eval > EVAL_BUDGET_S and i + EVAL_CHUNK < len(candidates):
                eval_truncated = True
                log(f"  ⚠ 评估超预算（{int(time.time() - t_eval)}s > {EVAL_BUDGET_S}s），"
                    f"截断：已评 {len(judged)}/{len(candidates)} 篇")
                break
    except Exception as e:
        # 评估是核心环节，失败不应让日报丢失：记为空结果继续，
        # keeps/top 全为 0，日报会标注「候选全部为 skip 或评估失败」。
        log(f"  ✗ 评估失败: {str(e)[:120]}")
        judged = []
    if eval_truncated:
        log(f"  评估完成（截断）：keep×{sum(1 for p in judged if p.get('judgment', {}).get('verdict') == 'keep')}"
            f" / 已评 {len(judged)}/{len(candidates)}")

    keeps_n = sum(1 for p in judged
                  if p.get("judgment", {}).get("verdict") == "keep")
    skips_n = sum(1 for p in judged
                  if p.get("judgment", {}).get("verdict") == "skip")
    unsure_n = len(judged) - keeps_n - skips_n
    log(f"  评估完成：keep={keeps_n} skip={skips_n} unsure={unsure_n}")

    try:
        top = paper_eval.pick_top(
            _focus_first(judged, focus_chlorella, prefer_english),
            limit=top_limit)
    except Exception as e:
        log(f"  ✗ 精选失败: {str(e)[:120]}")
        top = []
    log(f"  精选 Top{len(top)}")

    # 全文获取：Top N 逐篇抓 EBI 全文（PMC 直链被反爬，EBI REST 可达）
    try:
        import paper_fetch
    except Exception as e:
        log(f"  ⚠ paper_fetch 导入失败，跳过全文获取: {e}")
        paper_fetch = None
    if paper_fetch:
        log(f"  ▸ 全文获取 {len(top)} 篇（EBI EuropePMC，预算 {FULLTEXT_BUDGET_S}s）")
        t_fulltext = time.time()
        for idx, p in enumerate(top):
            src = p.get("source", "")
            if time.time() - t_fulltext > FULLTEXT_BUDGET_S:
                p["fulltext"] = {"ok": False,
                                 "error": "全文预算耗尽，未尝试（非 OA 论文通常无全文）"}
                log(f"    ⊘ {src}: 全文预算耗尽，跳过剩余 {len(top) - idx} 篇")
                continue
            try:
                r = paper_fetch.fetch_fulltext(src)
            except Exception as e:
                r = {"ok": False, "error": str(e)[:120]}
            p["fulltext"] = r
            if r.get("ok"):
                log(f"    ✓ {src} → {r['chars']} 字符  {r['path']}")
            else:
                log(f"    ✗ {src}: {r.get('error', '未知错误')}")

    # Zotero 入库：所有 keep 篇都归档（用户要求"所有论文放 Zotero"），
    # 全部 keep 入库并写「评估思路」子笔记（用户要求所有论文都要有思路笔记）；
    # unsure/skip 不入库。
    zotero_pool = [p for p in judged
                   if p.get("judgment", {}).get("verdict") == "keep"]
    log(f"  ▸ Zotero 归档 keep×{len(zotero_pool)}（全部入库并写思路笔记）")
    zotero = {"ok": 0, "failed": 0, "skipped": 0, "notes": 0, "topics": 0}
    try:
        zotero = _zotero_add(zotero_pool, note_only_top=None)
    except Exception as e:
        log(f"  ✗ Zotero 入库失败: {str(e)[:120]}")

    _write_report(top, len(judged), keeps_n, skips_n, unsure_n, zotero)
    return {"status": "ok", "candidates": len(judged),
            "keeps": keeps_n, "skips": skips_n, "unsure": unsure_n,
            "zotero": zotero,
            "top": [{"title": p.get("title", "无标题"),
                     "source": p.get("source", "无来源"),
                     "verdict": p.get("judgment", {}).get("verdict", "?"),
                     "novelty": p.get("judgment", {}).get("novelty", ""),
                     "fulltext": (p.get("fulltext") or {}).get("path")}
                    for p in top],
            "report": str(REPORT_DIR / f"daily_watch_"
                          f"{datetime.datetime.now().strftime('%Y-%m-%d')}.md")}


def _source_to_identifier(source: str) -> str | None:
    """把来源转成 Zotero add_by_identifier 接受的标识（DOI/PMID）。

    add_by_identifier 支持 DOI/arXiv/PMID，不支持 pmcid；pmcid 先经 EBI
    反查 DOI。查不到就返回 None（该篇跳过 Zotero，不影响流程）。
    """
    s = source.strip()
    low = s.lower()
    if low.startswith("doi:") or low.startswith("pmid:"):
        return s
    if low.startswith("pmcid:"):
        pmcid = s.split(":", 1)[1].strip()
        try:
            import paper_fetch
            url = (f"https://www.ebi.ac.uk/europepmc/webservices/rest/search"
                   f"?query=PMCID:{pmcid}&format=json&pageSize=1")
            # paper_fetch._get 带协议/主机/IP 边界校验，可安全复用
            data = json.loads(paper_fetch._get(url, timeout=30))
            hits = data.get("resultList", {}).get("result", [])
            if hits and hits[0].get("doi"):
                return f"doi:{hits[0]['doi']}"
        except Exception:
            return None
    return None


def _zotero_running() -> bool:
    """探测 Zotero MCP 23120 是否在线（轻量：尝试 get_libraries）。"""
    try:
        _mcp_call("get_libraries", {}, retries=0)
        return True
    except Exception:
        return False


def _start_zotero() -> bool:
    """启动 Zotero 桌面端（不依赖 09:55 的 DailyPaper-Zotero-Start 任务）。"""
    if not ZOTERO_EXE.is_file():
        log(f"  ✗ 找不到 Zotero: {ZOTERO_EXE}")
        return False
    try:
        subprocess.Popen([str(ZOTERO_EXE)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except Exception as e:
        log(f"  ✗ 启动 Zotero 失败: {e}")
        return False


# _ZOTERO_MCP_CALL 与 ZOTERO_EXE 在文件头部随 bases 一起定义


def _mcp_call(name: str, args: dict, retries: int = 2) -> dict:
    """经 mcp_call.py 调 Zotero MCP。偶发慢（urllib 60s 超时）自动退避重试。

    退避与 paper_fetch._get 的 8/16/24s 同构——线性增长而非固定 20s，
    给 MCP 服务端更多恢复时间。retries 默认 2（共 3 次尝试）。
    """
    last: Exception | None = None
    for attempt in range(retries + 1):
        proc = subprocess.run(
            [str(WB_PY), str(_ZOTERO_MCP_CALL), name, json.dumps(args)],
            capture_output=True, text=True, timeout=300, encoding="utf-8",
        )
        if proc.returncode != 0:
            # mcp_call.py 零异常处理：HTTPError/连接拒绝全以 traceback 进 stderr。
            # 截断 200 字会丢掉真正原因（日志里常见截断的 traceback），放宽到 300。
            last = RuntimeError((proc.stderr or proc.stdout).strip()[:300])
            if attempt < retries:
                time.sleep(20 * (attempt + 1))   # 20s → 40s → 60s
                continue
            raise last
        try:
            return json.loads(proc.stdout)
        except ValueError as e:
            # mcp_call.py 的 SSE 拼接缺陷：无 data 行 / 多事件粘连 / 200 HTML
            # 都会让 stdout 不是单个合法 JSON。视为一次失败，退避重试；耗尽再抛。
            last = RuntimeError("MCP 返回非 JSON: " + str(e)[:120])
            if attempt < retries:
                time.sleep(20 * (attempt + 1))
                continue
            raise last
    raise last  # unreachable


def _zotero_existing_ids(collection_key: str = "6EJMDI2M") -> set[str]:
    """拉取 Zotero 分类现有 DOI/PMID/PMCID（大写），供检索阶段前置去重。
    失败返回空集合，不阻塞主流程——入库时 _zotero_add 还有一层去重兜底。
    """
    existing: set[str] = set()
    try:
        r0 = _mcp_call("get_collection_items",
                       {"collectionKey": collection_key, "limit": 500})
        content0 = (r0.get("result", {}) or {}).get("content") or [{}]
        text0 = content0[0].get("text", "[]") if content0 else "[]"
        items = json.loads(text0) if isinstance(text0, str) else []
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                for k in ("DOI", "PMID", "PMCID"):
                    v = (it.get(k) or "").strip().upper()
                    if v:
                        existing.add(v)
        log(f"  ▸ 前置去重：Zotero「文献雷达」已有 {len(existing)} 个标识")
    except Exception as e:
        log(f"  ⚠ 前置去重拉取失败（入库时仍会去重）: {str(e)[:80]}")
    return existing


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


def _ensure_day_collection(parent_key: str, day: str) -> str | None:
    """查找/创建日期子分类「文献雷达 > YYYY-MM-DD」，返回其 key。

    parentCollection 是 create_collection 的正确参数名（早期版本误用
    parentKey 导致游离分类，已修复）。失败返回 None，调用方退化为父分类。
    """
    try:
        r = _mcp_call("get_subcollections", {"collectionKey": parent_key})
        subs = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", "[]"))
        if isinstance(subs, list):
            for s in subs:
                if s.get("name") == day and s.get("key"):
                    return s["key"]
        # 不存在则创建
        r2 = _mcp_call("create_collection", {
            "name": day, "parentCollection": parent_key})
        data = json.loads(r2.get("result", {}).get("content", [{}])[0].get("text", "{}"))
        return data.get("key")
    except Exception as e:
        log(f"  ⚠ 日期子分类获取/创建失败，退化为父分类: {str(e)[:80]}")
        return None


# ── 主题子分类（2026-12-17：12:00 路也按研究主题归类，与早路对齐） ──
# 词表与 D:\05_Soft\HermesSci\radar\zotero_export.py 同步（加权打分，泛词降权避免误伤）。
# 内嵌而非跨目录 import：12:00 走 cmd.exe /c run_watch.bat，保持本脚本自包含、零新增依赖。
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


def _ensure_topic_collections(parent_key: str) -> dict:
    """确保 9 个主题子分类存在，返回 {主题名: key}；失败的主题跳过、不阻塞。"""
    names = [n for n, _ in TOPIC_KEYWORDS] + [TOPIC_FALLBACK]
    keys: dict = {}
    try:
        r = _mcp_call("get_subcollections", {"collectionKey": parent_key})
        subs = json.loads(r.get("result", {}).get("content", [{}])[0].get("text", "[]"))
        existing = ({s.get("name"): s.get("key") for s in subs
                     if isinstance(s, dict) and s.get("name") and s.get("key")}
                    if isinstance(subs, list) else {})
    except Exception as e:
        log(f"  ⚠ 主题子分类拉取失败（将尝试重建）: {str(e)[:60]}")
        existing = {}
    for name in names:
        if name in existing:
            keys[name] = existing[name]
            continue
        try:
            r2 = _mcp_call("create_collection", {
                "name": name, "parentCollection": parent_key})
            data = json.loads(r2.get("result", {}).get("content", [{}])[0].get("text", "{}"))
            if data.get("key"):
                keys[name] = data["key"]
        except Exception as e:
            log(f"  ⚠ 主题子分类「{name}」创建失败: {str(e)[:60]}")
    return keys


def _file_into_topic(item_key: str, paper: dict, topic_keys: dict) -> str | None:
    """把已入库条目归入对应主题子分类（只加关联，不建新条目）。

    成功返回主题名，失败返回 None；任何异常都吞掉、不阻塞入库主流程。
    """
    if not item_key:
        return None
    title = str(paper.get("title") or "")
    abstract = str(paper.get("abstract") or paper.get("summary")
                   or paper.get("snippet") or "")
    topic = _classify_topic(title, abstract)
    tkey = topic_keys.get(topic)
    if not tkey:
        return None
    try:
        _mcp_call("add_items_to_collection",
                  {"itemKeys": [item_key], "collectionKey": tkey})
        log(f"    ◈ 主题归类「{topic}」← {title[:36]}")
        return topic
    except Exception as e:
        log(f"    ⚠ 主题归类失败「{topic}」: {str(e)[:60]}")
        return None


def _zotero_add(top: list[dict], collection_key: str = "6EJMDI2M",
                note_only_top: int | None = None) -> dict:
    """把论文加入 Zotero「文献雷达」分类。

    top 是要入库的论文列表（通常是所有 keep）。
    note_only_top：只对前 N 篇写「评估思路」子笔记（N=top_limit 时只有
    Top3 写笔记，其余 keep 只入库不写笔记），None 表示全部写。
    走模块级 _mcp_call（subprocess 调 mcp_call.py）；Zotero 未启动时
    自动拉起，拉不起才降级 skipped，不阻塞主流程。
    """
    result = {"ok": 0, "failed": 0, "skipped": 0, "notes": 0, "topics": 0}

    if not _ZOTERO_MCP_CALL.is_file():
        log(f"  ✗ 找不到 Zotero MCP 调用脚本: {_ZOTERO_MCP_CALL}")
        result["skipped"] = len(top)
        return result
    if not _zotero_running():
        # Zotero 未启动：先尝试自己拉起（用户要求 daily_watch 不依赖 09:55 任务）
        log("  ▸ Zotero 未启动，尝试拉起...")
        if _start_zotero():
            for _ in range(24):   # 最多等 120s（实测冷启动 + MCP 插件加载约 70-90s）
                time.sleep(5)
                if _zotero_running():
                    log("  ✓ Zotero 已就绪")
                    break
            else:
                log("  ✗ Zotero 拉起后 120s 仍不可用，跳过入库")
                result["skipped"] = len(top)
                return result
        else:
            log("  ✗ Zotero 拉起失败，跳过入库")
            result["skipped"] = len(top)
            return result

    # 前置去重：拉分类现有 DOI/PMID，add 前比对，防重复导入
    #（add_by_identifier 的 skipExisting 在连续调用时不可靠，实测会产生重复条目）
    existing: set[str] = set()
    try:
        r0 = _mcp_call("get_collection_items", {"collectionKey": collection_key, "limit": 500})
        # result.content[0].text 结构不保证：MCP 异常时 content 可能缺/text 非字符串。
        # 先校验结构再 json.loads，避免 ValueError 被外层吞成"退化为 skipExisting"
        # 却不知是网络故障还是结构变化。
        content0 = (r0.get("result", {}) or {}).get("content") or [{}]
        text0 = content0[0].get("text", "[]") if content0 else "[]"
        if isinstance(text0, str):
            items = json.loads(text0)
        else:
            log(f"  ⚠ 去重响应结构异常（text 非 str: {type(text0).__name__}），退化为 skipExisting")
            items = []
        if isinstance(items, list):
            for it in items:
                if not isinstance(it, dict):
                    continue
                for k in ("DOI", "PMID", "PMCID"):
                    v = (it.get(k) or "").strip().upper()
                    if v:
                        existing.add(v)
    except Exception as e:
        log(f"  ⚠ 去重拉取失败，退化为 skipExisting: {str(e)[:80]}")
        existing = set()   # 去重失败不阻塞，退化为 skipExisting

    # 按日期子分类归档：「文献雷达 > YYYY-MM-DD」，查/建子分类（parentCollection 参数）
    today_str = datetime.datetime.now().strftime("%Y-%m-%d")
    target_key = _ensure_day_collection(collection_key, today_str)

    # 主题子分类（2026-12-17）：确保 9 个主题存在，入库后按标题归入对应主题
    topic_keys = _ensure_topic_collections(collection_key)

    log(f"  ▸ Zotero 入库 {len(top)} 篇 → "
        f"{'文献雷达 > ' + today_str if target_key else '文献雷达'}"
        f"（分类内已有 {len(existing)} 个标识；主题子分类 {len(topic_keys)} 个）")
    # 笔记写入限流：MCP 半死状态下 write_note 每篇白等 2×300s（重试上限），
    # 连续失败 3 次就停笔记环节——入库照常，不再为每篇笔记耗掉十分钟。
    note_fails = 0
    NOTE_FAIL_LIMIT = 3
    # 入库熔断：MCP 半死时 add_by_identifier 每篇 ~66s 全失败，连续 3 篇即停，
    # 剩余篇目写入失败队列次日补入（本次日报仍完整落盘）。
    add_fails_streak = 0
    ADD_FAIL_LIMIT = 3
    pending = _pending_load()
    if pending:
        log(f"  ▸ 失败队列有 {len(pending)} 篇待补入，先尝试补入...")
        # 把队列里的条目并入本次待入库列表（按标识去重，排在前面优先补）
        pending_idents = {str(x.get("ident", "")).lower() for x in pending}
        top = [p for p in top
               if str(_source_to_identifier(p.get("source", "")) or "").lower() not in pending_idents] + pending
        log(f"  ▸ 合并后待入库 {len(top)} 篇（队列 {len(pending)} 篇优先）")
    for idx, p in enumerate(top):
        # 队列条目自带 ident（避免重复联网反查），新候选从 source 解析
        ident = p.get("ident") or _source_to_identifier(p.get("source", ""))
        if not ident:
            log(f"    - 跳过（无 DOI/PMID）: {p.get('title', '?')[:40]}")
            result["skipped"] += 1
            continue
        # ident 形如 "doi:xxx"/"pmid:xxx"，取冒号后的值与已有标识比对
        val = ident.split(":", 1)[1].strip().upper()
        if val in existing:
            log(f"    = {ident} → 已在库中，跳过")
            result["ok"] += 1
            continue
        try:
            r = _mcp_call("add_by_identifier", {
                "identifiers": [ident],
                # 优先入日期子分类；没有子分类则入父分类
                "collectionKey": target_key or collection_key,
                "skipExisting": True,
            })
            content = r.get("result", {}).get("content", [{}])
            text = content[0].get("text", "{}") if content else "{}"
            data = json.loads(text)
            results = data.get("data", {}).get("results", [])
            status = results[0].get("status", "?") if results else "?"
            if status in ("imported", "duplicate", "existing", "exists"):
                result["ok"] += 1
                _pending_remove(pending, ident)  # 补入成功，移出队列
                log(f"    ✓ {ident} → {status}")
                # 主题归类：归入对应主题子分类（与早路一致）。
                # 新增条目必归类；exists/duplicate 若返回 itemKey 也补归类（弥补历史遗漏）。
                # 归类失败只记日志，不影响入库结果。
                new_key = (results[0].get("item") or {}).get("itemKey") if results else None
                if _file_into_topic(new_key, p, topic_keys):
                    result["topics"] += 1
                # 「思路」作为子笔记挂到论文条目下（全部 keep 都写，保持全覆盖）
                # 已在库中的（exists/duplicate）说明之前写过笔记，不重复写
                if status == "imported" and (note_only_top is None or idx < note_only_top):
                    if note_fails >= NOTE_FAIL_LIMIT:
                        log(f"    ⊘ 笔记环节已限流（连续 {note_fails} 次失败），跳过剩余笔记")
                        continue
                    item_key = (results[0].get("item") or {}).get("itemKey") if results else None
                    if _write_thought_note(item_key, p):
                        result["notes"] += 1
                    else:
                        note_fails += 1
            else:
                # add_by_identifier 解析失败（常见于中文期刊 DOI 未被 CrossRef 索引），
                # 用候选已有题录信息 write_item 兜底建条目，避免"每天有新文献"落空。
                fb_key = _zotero_write_fallback(p, target_key or collection_key)
                if fb_key:
                    result["ok"] += 1
                    _pending_remove(pending, ident)  # 兜底成功，移出队列
                    log(f"    ✓ {ident} → write_item 兜底成功（{fb_key}）")
                    # 兜底入库的条目同样归入主题子分类
                    if _file_into_topic(fb_key, p, topic_keys):
                        result["topics"] += 1
                    if note_only_top is None or idx < note_only_top:
                        if note_fails >= NOTE_FAIL_LIMIT:
                            log(f"    ⊘ 笔记环节已限流（连续 {note_fails} 次失败），跳过剩余笔记")
                        elif _write_thought_note(fb_key, p):
                            result["notes"] += 1
                        else:
                            note_fails += 1
                else:
                    result["failed"] += 1
                    add_fails_streak += 1
                    log(f"    ✗ {ident} → {status}（兜底也失败）")
                    _pending_enqueue(pending, ident, p)
        except Exception as e:
            result["failed"] += 1
            add_fails_streak += 1
            # stderr 末 300 字常含真正的异常类型，前 300 字只有 traceback 头
            err = str(e)
            log(f"    ✗ {ident}: {err[:120]} … {err[-160:]}")
            _pending_enqueue(pending, ident, p)
        # 连续失败熔断：不再为每篇徒劳等 66s，剩余全部入队
        if add_fails_streak >= ADD_FAIL_LIMIT:
            remaining = top[idx + 1:]
            for rp in remaining:
                rid = _source_to_identifier(rp.get("source", ""))
                if rid:
                    result["failed"] += 1
                    _pending_enqueue(pending, rid, rp)
            log(f"    ⊘ 连续 {add_fails_streak} 篇入库失败，熔断：剩余 {len(remaining)} 篇入失败队列次日补入")
            break
    _pending_save(pending)
    return result


def _write_thought_note(item_key: str | None, paper: dict) -> bool:
    """把评估思路（创新点/证据/短板/理由）写成 Zotero 子笔记挂在论文条目下。

    用户要求「论文+思路」统一保存在 Zotero：点开条目即见判断依据。
    note 写入失败不影响入库结果（容错降级）。
    """
    if not item_key:
        return False
    j = paper.get("judgment", {}) or {}
    if not j:
        return False
    today = datetime.datetime.now().strftime("%Y-%m-%d")
    # 全文行：成功显示字符量，失败显示精确诊断（旧版只显示“未获取”）
    _ft = paper.get("fulltext") or {}
    _ft_line = (f"全文: ✓ {_ft.get('chars', 0)} 字符" if _ft.get("ok")
                else f"全文: ✗ {_ft.get('error', '未获取')}")
    if (paper.get("fulltext") or {}).get("is_metadata_only"):
        _ft_line = (f"全文: ⚠ 元数据已归档 {_ft.get('chars', 0)} 字符")

    note = [
        f"# 评估思路 · {today}",
        "",
        f"**判定**: {j.get('verdict', '?').upper()}（{EVAL_MODEL_LABEL} 逐篇评估）",
        "",
        f"## 创新点",
        j.get("novelty", "—"),
        "",
        f"## 证据原文（摘要照抄）",
        j.get("evidence", "—"),
        "",
        f"## 短板",
        j.get("detractor", "—"),
        "",
        f"## 判断理由",
        j.get("why", "—"),
        "",
        f"---",
        f"来源: daily_watch 定时任务（近 3 年滚动窗检索→逐篇评估→Top3 精选）",
        _ft_line,
    ]
    try:
        r = _mcp_call("write_note", {
            "action": "create",
            "parentKey": item_key,
            "content": "\n".join(note),
            "tags": ["daily_watch", "评估思路"],
        })
        # 成功时 result.content 通常含 note 的 key；失败时 result.isError 为真
        err = r.get("result", {}).get("isError")
        if err:
            log(f"    ⚠ 思路笔记写入失败: {str(r)[:100]}")
            return False
        log(f"    ✎ 思路笔记已挂到 {item_key}")
        return True
    except Exception as e:
        log(f"    ⚠ 思路笔记异常: {str(e)[:80]}")
        return False


def _zotero_write_fallback(paper: dict, collection_key: str | None) -> str | None:
    """add_by_identifier 解析失败时，用候选已有题录信息直接建条目。

    中文期刊 DOI 常未被 CrossRef/DataCite 索引，Zotero 的 add_by_identifier
    解析会返回 counts.error（实测 5/9 篇中文 DOI 如此）。但候选本身带完整题录
    （标题/作者/摘要/日期/DOI），可用 Zotero MCP 的 write_item + fields 建条目，
    字段结构见插件 schema：fields 是 {title, abstractNote, date, DOI, publicationTitle}。

    返回新建条目 itemKey，失败返回 None。字段名写错会静默产生 "No Title" 空条目，
    故建后不做读回校验（避免误判），而是严格按 schema 构造 fields。
    """
    title = str(paper.get("title") or "").strip()
    if not title:
        return None
    ident = _source_to_identifier(paper.get("source", "")) or ""
    doi = ident.split(":", 1)[1].strip() if ident.lower().startswith("doi:") else ""
    iso = ""
    dates = paper.get("dates", "") or ""
    marker = "updated "
    idx = dates.find(marker)
    if idx >= 0:
        iso = dates[idx + len(marker):].strip().split(";")[0].strip()

    fields = {"title": title}
    abstract = str(paper.get("abstract") or "").strip()
    if abstract and abstract != "（无摘要）":
        fields["abstractNote"] = abstract
    if doi:
        fields["DOI"] = doi
    if iso:
        fields["date"] = iso
    src = str(paper.get("source") or "").strip()
    journal = paper.get("journal") or paper.get("publicationTitle")
    if journal:
        fields["publicationTitle"] = str(journal)

    # 作者：候选 authors 可能是 "Zhang Y, Li X" 或中文姓名，用逗号拆
    creators = []
    authors_raw = str(paper.get("authors") or "").strip()
    if authors_raw:
        for name in authors_raw.split(",")[:10]:
            name = name.strip()
            if not name:
                continue
            parts = name.rsplit(" ", 1)
            if len(parts) == 2 and len(parts[0]) <= 40:
                creators.append({"creatorType": "author",
                                 "firstName": parts[0].strip(), "lastName": parts[1].strip()})
            else:
                creators.append({"creatorType": "author", "name": name})

    payload = {"action": "create", "itemType": "journalArticle",
               "fields": fields, "tags": ["daily_watch", "PubScholar" if src else "文献雷达"]}
    if creators:
        payload["creators"] = creators
    try:
        r = _mcp_call("write_item", payload)
        content = r.get("result", {}).get("content", [{}])
        text = content[0].get("text", "{}") if content else "{}"
        data = json.loads(text)
        if not data.get("success"):
            log(f"    ⚠ write_item 兜底失败: {str(data.get('error', '?'))[:80]}")
            return None
        item_key = (data.get("data") or {}).get("itemKey")
        # 归入目标日期子分类
        if item_key and collection_key:
            try:
                _mcp_call("add_items_to_collection", {
                    "itemKeys": [item_key], "collectionKey": collection_key})
            except Exception:
                pass   # 分类失败不阻塞——条目已建成
        return item_key
    except Exception as e:
        log(f"    ⚠ write_item 兜底异常: {str(e)[:80]}")
        return None


def _ensure_ollama() -> bool:
    """Ollama 离线时尝试拉起（ingest/评估都依赖它）。"""
    import urllib.request
    try:
        urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=5).read()
        return True
    except Exception:
        log("  ▸ Ollama 离线，尝试拉起...")
        try:
            subprocess.Popen(["ollama", "serve"],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            for _ in range(12):   # 最多等 60s
                time.sleep(5)
                try:
                    urllib.request.urlopen("http://127.0.0.1:11434/api/tags",
                                           timeout=5).read()
                    log("  ✓ Ollama 已就绪")
                    return True
                except Exception:
                    continue
        except Exception as e:
            log(f"  ✗ 拉起失败: {e}")
    return False


# Europe PMC 小球藻专项检索（开放 API，零 Key、真实日期、覆盖 MED/PMC 全文）
# 补 firecrawl 的短板：firecrawl 的 created 字段异常（未来日期）、小球藻召回不足。
# 只在 --europepmc + 增量模式启用，12:00 常规路不受影响。
EPMC_QUERY = '(TITLE_ABS:"Chlorella" OR TITLE_ABS:"小球藻" OR TITLE_ABS:"Chlorella vulgaris")'
EPMC_LIMIT = 10   # 每轮最多补 10 篇小球藻候选（近 N 天命中通常 < 10）


# PubScholar（中科院公益学术平台）小球藻中文文献专项。
# 无公开 API：检索接口需签名头且与浏览器会话绑定（裸 HTTP 直调实测 403），
# 故用本机 Playwright 无头浏览器跑一次检索、拦截其响应拿 JSON（免登录、实测无验证码）。
# 中文期刊 date 多为年份精度（如 "2026"），不能套用「近 N 天」过滤，故单独去重后追加。
PUBSCHOLAR_URL = "https://pubscholar.cn/explore"
PUBSCHOLAR_INPUT = 'input[placeholder="发现你感兴趣的内容..."]'
PUBSCHOLAR_LIMIT = 10
PUBSCHOLAR_KEYWORD = "小球藻"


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


def run_pubscholar(keyword: str = PUBSCHOLAR_KEYWORD,
                   limit: int = PUBSCHOLAR_LIMIT) -> dict:
    """Playwright 无头检索 PubScholar，拦截响应拿 JSON，转候选。

    返回 {"status", "candidates", "hit_count", "_candidates"}。失败/风控降级为空，
    不影响主路。签名与会话绑定，故不复用、不做裸 HTTP 直调（实测 403）。
    """
    try:
        from playwright.sync_api import sync_playwright
    except Exception as e:
        log(f"  ✗ PubScholar 跳过：Playwright 不可用（{str(e)[:80]}）")
        return {"status": "error", "candidates": 0, "hit_count": 0, "_candidates": []}

    log(f"  ▸ PubScholar 小球藻中文专项：检索「{keyword}」，最多 {limit} 篇")
    captured: list = []
    captcha_seen = False

    def _on_response(resp):
        try:
            rq = resp.request
            if (rq.method == "POST" and rq.url.endswith("/articles")
                    and keyword in (rq.post_data or "")):
                captured.append(resp)
        except Exception:
            pass

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context()
            page = ctx.new_page()
            page.on("response", _on_response)
            page.goto(PUBSCHOLAR_URL, wait_until="networkidle", timeout=60000)
            page.wait_for_selector(PUBSCHOLAR_INPUT, timeout=15000)
            box = page.locator(PUBSCHOLAR_INPUT).first
            box.fill(keyword)
            box.press("Enter")
            page.wait_for_timeout(8000)
            body = ""
            try:
                body = page.locator("body").inner_text()[:5000]
            except Exception:
                pass
            captcha_seen = any(w in body for w in
                               ("验证码", "captcha", "安全验证", "滑块", "访问频繁"))
            data = None
            for resp in captured:
                try:
                    d = resp.json()
                    if isinstance(d, dict) and d.get("content"):
                        data = d
                        break
                except Exception:
                    continue
            browser.close()
    except Exception as e:
        log(f"  ✗ PubScholar 浏览器检索失败（{type(e).__name__}: {str(e)[:80]}）")
        return {"status": "error", "candidates": 0, "hit_count": 0, "_candidates": []}

    if captcha_seen:
        log("  ✗ PubScholar 触发风控验证码，本次跳过（不影响主路）")
        return {"status": "captcha", "candidates": 0, "hit_count": 0, "_candidates": []}
    if not data:
        log("  ✗ PubScholar 未捕获到检索响应，本次跳过")
        return {"status": "error", "candidates": 0, "hit_count": 0, "_candidates": []}

    candidates = []
    for item in data.get("content", [])[:limit]:
        c = _pub_item_to_candidate(item)
        if c:
            candidates.append(c)
    log(f"    PubScholar 命中 {data.get('total', len(candidates))} 篇，"
        f"转入候选 {len(candidates)} 篇（有 DOI）")
    return {"status": "ok", "candidates": len(candidates),
            "hit_count": data.get("total", len(candidates)),
            "_candidates": candidates}


def run_europepmc_chlorella(days: int, limit: int = EPMC_LIMIT) -> dict:
    """Europe PMC REST 检索近 N 天小球藻论文，转成与 firecrawl 候选同结构的 dict。

    返回 {"status", "candidates", "hit_count", "_candidates"}。失败降级为空候选，
    不阻塞主流程（firecrawl 那路照常跑）。source 优先 doi: 其次 pmid:，
    与 _source_key/_source_to_identifier/_filter_incremental 完全兼容。
    """
    import urllib.request
    import urllib.parse
    today = datetime.date.today()
    frm = today - datetime.timedelta(days=days)
    query = f"{EPMC_QUERY} AND FIRST_PDATE:[{frm.isoformat()} TO {today.isoformat()}]"
    url = ("https://www.ebi.ac.uk/europepmc/webservices/rest/search?"
           + urllib.parse.urlencode({
               "query": query, "format": "json", "pageSize": limit,
               "sort": "FIRST_PDATE_D desc", "resultType": "core",
           }))
    log(f"  ▸ Europe PMC 小球藻专项：{frm.isoformat()} 至今，最多 {limit} 篇")
    data = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as e:
            log(f"    ↻ EPMC 请求失败（{type(e).__name__}），重试 {attempt + 1}/3")
            if attempt < 2:
                time.sleep(3)
    if data is None:
        log("  ✗ Europe PMC 检索失败，跳过专项补充（不影响 firecrawl 主路）")
        return {"status": "error", "candidates": 0, "hit_count": 0,
                "_candidates": []}

    hits = data.get("resultList", {}).get("result", []) or []
    candidates: list[dict] = []
    for r in hits:
        doi = (r.get("doi") or "").strip()
        pmid = (r.get("pmid") or "").strip()
        pmcid = (r.get("pmcid") or "").strip()
        if doi:
            source = f"doi:{doi}"
        elif pmid:
            source = f"pmid:{pmid}"
        elif pmcid:
            source = f"pmcid:{pmcid}"
        else:
            rid = (r.get("id") or "").strip()
            if not rid:
                continue
            source = f"pmid:{rid}"
        pubdate = (r.get("firstPublicationDate") or
                   f"{r.get('pubYear', '')}-01-01").strip()
        abstract = (r.get("abstractText") or "").strip() or "（无摘要）"
        # 每篇独立 _query：避免 _eval_and_report 的「每查询取 EVAL_PER_KW 篇」
        # 把整批小球藻候选砍到 3 篇；也让 _focus_first 能识别专项来源。
        candidates.append({
            "title": (r.get("title") or "").strip().rstrip("."),
            "source": source,
            "authors": (r.get("authorString") or "").strip(),
            "dates": f"created {pubdate}; updated {pubdate}",
            "abstract": abstract,
            "_query": f"epmc:{r.get('id', pmid or source)}",
            "_source": "EuropePMC",
            "pmid": pmid, "pmcid": pmcid, "doi": doi,
        })
    log(f"    EPMC 命中 {data.get('hitCount', len(hits))} 篇，转入候选 {len(candidates)} 篇")
    return {"status": "ok", "candidates": len(candidates),
            "hit_count": data.get("hitCount", len(hits)),
            "_candidates": candidates}


def run_openalex_generic(keywords: list[str], size: int,
                         from_date: str | None = None) -> dict:
    """OpenAlex 主路：逐关键词检索近窗论文，转成与 firecrawl 候选同结构的 dict。

    2026-12-22 方案 B：firecrawl 未认证接口间歇性 fetch failed（12-17 全批失败、
    12-21 卡死被强杀），改以 OpenAlex 开放 API 为主路——实测 1-3s 稳定、零 Key。
    候选结构与 _parse_papers_from_file / EPMC 补充完全一致，source 用 doi:/pmid:
    前缀兼容 _source_key/_candidate_keys/_filter_incremental；_query 用真实关键词，
    保证 _eval_and_report 的「每词 EVAL_PER_KW 篇」截断按课题多样性生效。
    失败/超时降级为空候选，不阻塞主流程。返回 dict 含 _candidates 与 failed_keywords。
    """
    import urllib.request
    import urllib.parse

    if not keywords:
        log("  无关键词，跳过 OpenAlex 检索")
        return {"status": "skipped", "candidates": 0, "top": [],
                "_candidates": [], "failed_keywords": []}

    if from_date:
        frm = from_date
    else:
        frm = (datetime.date.today()
               - datetime.timedelta(days=365 * WINDOW_YEARS)).isoformat()
    log(f"  ▸ OpenAlex 主路：{len(keywords)} 个关键词，每词 {size} 条，{frm} 至今")

    all_candidates: list[dict] = []
    failed_keywords: list[str] = []

    def inv_to_abstract(inv: dict | None) -> str:
        """OpenAlex 的 abstract_inverted_index 还原成正文；无摘要标注。"""
        if not inv:
            return "（无摘要）"
        try:
            positions: list[tuple[int, str]] = []
            for word, poss in inv.items():
                for p in poss:
                    positions.append((p, word))
            positions.sort()
            return " ".join(w for _, w in positions) or "（无摘要）"
        except Exception:
            return "（无摘要）"

    for kw in keywords:
        params = {
            "search": kw,
            # 上界卡到今天：OpenAlex 有预印本提前标注未来 publication_date（实测 2027）
            # 的脏数据，下推服务端过滤，避免日报出现未来日期。
            "filter": (f"from_publication_date:{frm},"
                       f"to_publication_date:{datetime.date.today().isoformat()}"),
            "sort": "publication_date:desc",
            "per-page": str(size),
            "mailto": "workbuddy-dailywatch@example.com",  # OpenAlex 礼貌池标识
        }
        url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
        data = None
        last_err = ""
        for attempt in range(3):
            try:
                with urllib.request.urlopen(url, timeout=20) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                break
            except Exception as e:
                last_err = f"{type(e).__name__}: {str(e)[:100]}"
                if attempt < 2:
                    time.sleep(2)
        if data is None:
            failed_keywords.append(kw)
            log(f"    ✗ OpenAlex「{kw[:24]}」失败（{last_err}）")
            continue
        hits = data.get("results", []) or []
        for r in hits:
            # DOI 形如 https://doi.org/10.1039/d6fb00237d —— 只去协议头，
            # 绝不能 rsplit('/') 取尾段（会把 10.1039/ 截掉，导致与 Zotero 去重失败）
            doi = _normalize_id((r.get("doi") or "").strip(), "doi:")
            pmid_raw = (r.get("ids", {}).get("pmid") or "").strip()
            pmid = _normalize_id(pmid_raw.rsplit("/", 1)[-1], "pmid:") if pmid_raw else ""
            if doi:
                source = f"doi:{doi}"
            elif pmid:
                source = f"pmid:{pmid}"
            else:
                # 无 DOI/PMID 的条目跳过（无法与 Zotero 去重、无法可靠入库）
                continue
            title = (r.get("title") or r.get("display_name") or "").strip().rstrip(".")
            if not title:
                continue
            pubdate = (r.get("publication_date") or "").strip()
            authors = ", ".join(
                (a.get("author") or {}).get("display_name", "")
                for a in (r.get("authorships") or [])[:6]
            ).strip(", ")
            all_candidates.append({
                "title": title,
                "source": source,
                "authors": authors,
                "dates": f"created {pubdate}; updated {pubdate}",
                "abstract": inv_to_abstract(r.get("abstract_inverted_index")),
                "_query": kw,
                "_source": "OpenAlex",
                "doi": doi,
                "pmid": pmid,
            })
        log(f"    OpenAlex「{kw[:24]}」→ {len(hits)} 篇（累计 {len(all_candidates)}）")

    log(f"  OpenAlex 主路完成：{len(all_candidates)} 篇候选，"
        f"失败关键词 {len(failed_keywords)} 个")
    return {"status": "ok" if all_candidates else "error",
            "candidates": len(all_candidates),
            "_candidates": all_candidates,
            "failed_keywords": failed_keywords}


def run_firebridge(keywords: list[str], size: int,
                   from_date: str | None = None,
                   sort: str = "date_desc") -> dict:
    """分批调 firebridge search（近 3 年 + date_desc），返回结构化候选 + 原文入库。

    2026-12-22 起降级为补充路：主路 OpenAlex 失败或候选严重不足时才调用。
    超时从 600s 收紧到 180s、失败退避从 30s 缩到 8s，避免单批卡 20 分钟。
    """
    if not keywords:
        log("  无关键词，跳过检索")
        return {"status": "skipped", "candidates": 0, "top": []}

    if not VENV_PY.is_file():
        log(f"  ✗ StudyLab venv 不存在: {VENV_PY}")
        return {"status": "error", "candidates": 0, "top": []}

    extra = ["--sort", sort]
    if from_date:
        extra += ["--from", from_date]

    ok_batches = 0
    all_candidates: list[dict] = []
    failed_keywords: list[str] = []   # 失败批次的关键词，供日报提示补跑
    for i in range(0, len(keywords), BATCH):
        batch = keywords[i:i + BATCH]
        log(f"  ▸ 批次 {i // BATCH + 1}：{len(batch)} 个关键词")
        proc, last_err = None, ""
        # 瞬时网络抖动常见；2026-12-22 收紧预算：单批 180s、退避 8s，
        # 避免主路已降级到此时还卡 20 分钟（旧值 600s×2 + 30s 是强杀主因）。
        for attempt in range(3):
            try:
                proc = subprocess.run(
                    [str(VENV_PY), "firebridge.py", "search", *batch,
                     "--limit", str(size), *extra],
                    cwd=str(LITERATURE / "scripts"),
                    capture_output=True, text=True, timeout=180, encoding="utf-8",
                )
                if proc.returncode == 0:
                    break
                last_err = f"rc={proc.returncode}: {proc.stderr.strip()[:200]}"
            except subprocess.TimeoutExpired:
                last_err = "批次超时（3 分钟）"
                proc = None
            except Exception as e:
                last_err = str(e)[:200]
                proc = None
            if attempt < 2:
                log(f"    ↻ 批次失败（{last_err[:80]}），8s 后重试（{attempt + 1}/2）")
                time.sleep(8)
        if proc is not None and proc.returncode == 0:
            ok_batches += 1
            # 反解本批写入的文件（save_markdown 幂等覆盖，文件名含首个关键词）
            for line in proc.stdout.splitlines():
                if "已写入" in line:
                    p = Path(line.split("已写入", 1)[1].strip())
                    if p.is_file():
                        # 文件名形如 firecrawl_search_<_ts>_<slug>.md，slug 即首个关键词
                        stem = p.stem
                        slug = stem.split("_", 3)[3] if stem.count("_") >= 3 else ""
                        all_candidates += _parse_papers_from_file(p, query=slug)
            log(f"    本批候选累计 {len(all_candidates)} 篇")
        else:
            failed_keywords += batch   # 重试后仍挂，关键词留待补跑
            log(f"  ✗ 批次失败 {last_err}（已重试）")

    return {"status": "ok" if ok_batches else "error",
            "candidates": len(all_candidates),
            "_candidates": all_candidates,
            "batches_ok": ok_batches,
            "batches_total": (len(keywords) + BATCH - 1) // BATCH,
            "failed_keywords": failed_keywords}


def _ingest() -> bool:
    """ingest 入库：Ollama 离线时由 _ensure_ollama 先拉起；仍失败则跳过，
    inbox 文件保留，下次手动 lit ingest。

    ingest.py 首行就查 Ollama（litlib.ollama_alive），离线时直接
    打印一句提示并返回 1——不先拉起的话，日志里只剩一个空"✗ ingest 失败"
    排不出方向（2026-12-07 00:24 那场就是）。
    """
    log("  ▸ ingest 入库")
    if not _ensure_ollama():
        log("  ✗ Ollama 离线，ingest 跳过（候选已落 inbox，可手动 lit ingest）")
        return False
    try:
        proc = subprocess.run(
            [str(VENV_PY), "ingest.py"],
            cwd=str(LITERATURE / "scripts"),
            capture_output=True, text=True, timeout=900, encoding="utf-8",
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                if line.startswith("完成："):
                    log(f"    {line.strip()}")
            return True
        # rc≠0 与超时分开通报：超时是"没跑完"，rc≠0 是"跑挂了"，排障方向不同
        log(f"  ✗ ingest 失败 rc={proc.returncode}: "
            f"stdout={proc.stdout.strip()[:200]} stderr={proc.stderr.strip()[:200]}")
    except subprocess.TimeoutExpired:
        log("  ✗ ingest 超时（15min 未完成）——inbox 文件保留，可手动 lit ingest 续跑")
    except Exception as e:
        log(f"  ✗ ingest 异常: {e}")
    return False


def save_state(state: dict) -> None:
    """把最近一次状态写到工作台 tasks_state/，供看板/页面读。

    原子写：先落 .tmp 再 os.replace——看板（workbench dashboard）每分钟轮询，
    直接 write_text 会让它读到写一半的 JSON。参照 workbench.py save_pipeline_state。
    """
    import os as _os
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    final = STATE_DIR / "daily_watch_state.json"
    tmp = STATE_DIR / "daily_watch_state.json.tmp"
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    _os.replace(tmp, final)


def prune_old_logs() -> None:
    """P2-1 日志轮转：90 天前的日志移入回收站（可恢复）。

    - 覆盖 LOG_DIR 下所有 *.log / *.out（daily_watch / harvest / migrate / rebuild /
      ingest / task_debug 等），不留空心目录；不动 missing_notes.json 等非日志数据。
    - 走 Windows 回收站（SHFileOperationW + FOF_ALLOWUNDO），不永久删除，符合
      「可恢复」偏好；单文件失败不阻塞主流程。
    - 90 天窗口远大于日常排查需要，体量小（当前 <1MB），不会误删近期日志。
    """
    import ctypes
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND), ("wFunc", wintypes.UINT),
            ("pFrom", wintypes.LPCWSTR), ("pTo", wintypes.LPCWSTR),
            ("fFlags", wintypes.USHORT), ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p), ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    try:
        cutoff = time.time() - 90 * 86400
        stale = [f for f in LOG_DIR.iterdir()
                 if f.is_file() and f.suffix.lower() in (".log", ".out")
                 and f.stat().st_mtime < cutoff]
        if not stale:
            log("  ♻ 日志轮转：无 90 天前日志")
            return
        # 双 NUL 结尾的宽字符串
        pfrom = "\0".join(str(f) for f in stale) + "\0\0"
        op = SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = 3                       # FO_DELETE
        op.pFrom = pfrom
        op.pTo = None
        op.fFlags = 0x40 | 0x10 | 0x04     # ALLOWUNDO | NOCONFIRMATION | SILENT
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if rc == 0:
            log(f"  ♻ 日志轮转：{len(stale)} 份 90 天前日志移入回收站（可恢复）")
        else:
            log(f"  ⚠ 日志轮转返回码 {rc}（{len(stale)} 份未处理，不阻塞）")
    except Exception as e:
        log(f"  ⚠ 日志轮转异常: {type(e).__name__}: {str(e)[:80]}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只体检不检索")
    ap.add_argument("--focus-chlorella", action="store_true",
                    help="精选时优先小球藻 keep（仅影响 Top 全文与日报排序）")
    ap.add_argument("--recent-days", type=int, default=0, metavar="N",
                    help="增量检索：只取最近 N 天发表的论文（0=用 WINDOW_YEARS 近 3 年）")
    ap.add_argument("--europepmc", action="store_true",
                    help="增量模式下追加 Europe PMC 小球藻专项检索（开放 API，需配合 --recent-days）")
    ap.add_argument("--pubscholar", action="store_true",
                    help="追加 PubScholar 小球藻中文文献专项（Playwright 无头检索，需配合 --recent-days）")
    ap.add_argument("--prefer-english", action="store_true",
                    help="精选时英文文献优先于中文（仅影响 Top 全文与日报排序，中文仍照常入库）")
    args = ap.parse_args()

    log("=" * 50)
    log(f"WorkBuddy 定时任务 daily_watch 启动（dry_run={args.dry_run}）")
    prune_old_logs()

    state: dict = {
        "task": "daily_watch",
        "run_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "health": health_check(),
    }

    if not args.dry_run:
        try:
            keywords = load_keywords()
            cfg = json.loads(RADAR_JSON.read_text(encoding="utf-8"))
            size = cfg.get("size_per_keyword", 4)
            # 时间窗：增量模式取最近 N 天，否则近 WINDOW_YEARS 年滚动窗。
            # 下推 firecrawl 服务端过滤；增量模式从源头避开已在库的老论文。
            if args.recent_days > 0:
                from_date = (datetime.datetime.now()
                             - datetime.timedelta(days=args.recent_days)).strftime("%Y-%m-%d")
                log(f"  时间窗: {from_date} 至今（增量：近 {args.recent_days} 天），排序 date_desc")
            else:
                from_date = (datetime.datetime.now()
                             - datetime.timedelta(days=365 * WINDOW_YEARS)).strftime("%Y-%m-%d")
                log(f"  时间窗: {from_date} 至今（近 {WINDOW_YEARS} 年），排序 date_desc")

            # 2026-12-22 方案 B：OpenAlex 为主路（稳定 1-3s、零 Key），
            # firecrawl 降级为补充——只在 OpenAlex 失败或候选严重不足时补位。
            oa = run_openalex_generic(keywords, size, from_date=from_date)
            candidates = oa.pop("_candidates", [])
            oa_failed = oa.get("failed_keywords", [])
            log(f"  ▸ 主路 OpenAlex：{len(candidates)} 篇候选，失败词 {len(oa_failed)} 个")

            # 补充触发条件：OpenAlex 整路失败，或候选数 < 关键词数（每词至少 1 篇）
            need_fallback = (oa["status"] == "error"
                             or len(candidates) < len(keywords))
            if need_fallback:
                log("  ▸ 启用 firecrawl 补充路（OpenAlex 失败/候选不足）")
                fb = run_firebridge(keywords, size, from_date=from_date)
                fb_candidates = fb.pop("_candidates", [])
                # 主路与补充路候选间去重（按 DOI/PMID），避免重复评估
                seen = {k for p in candidates if (k := _candidate_keys(p))}
                added = 0
                for p in fb_candidates:
                    keys = _candidate_keys(p)
                    if keys & seen:
                        continue
                    seen |= keys
                    candidates.append(p)
                    added += 1
                log(f"    firecrawl 补充：命中 {len(fb_candidates)}，新增 {added} 篇（去重后）")
                searched = dict(fb)
                searched["candidates"] = len(candidates)  # 合并后真实池大小
                # 两路都失败才算 error；任一路有候选即 ok（退出码不误报）
                searched["status"] = ("error" if not candidates
                                      else "ok")
                searched["openalex"] = {
                    "status": oa["status"], "candidates": oa["candidates"],
                    "failed_keywords": oa_failed,
                }
                searched["failed_keywords"] = list(dict.fromkeys(
                    oa_failed + searched.get("failed_keywords", [])))
            else:
                searched = dict(oa)
                searched["firecrawl"] = {"status": "skipped",
                                         "reason": "OpenAlex 主路候选充足"}
            # candidates 已是「OpenAlex 主路 + firecrawl 补充（若触发）」的合并列表，
            # searched 保留统计信息（_candidates 已 pop 掉），两者分工明确。

            # 增量模式：本地按 updated 日期 + Zotero 前置去重，从源头保证新文献。
            # 各路 created 字段异常（未来日期）、--from 下推不可靠，故本地过滤。
            if args.recent_days > 0:
                # Europe PMC 小球藻专项：开放 API、真实日期，补 firecrawl 召回不足。
                # 只在显式 --europepmc 时追加；失败降级为空，不影响 firecrawl 主路。
                if args.europepmc:
                    epmc = run_europepmc_chlorella(args.recent_days)
                    # 候选间去重：firecrawl 与 EPMC 可能捞到同一 DOI/PMID，
                    # 只追加主路尚未覆盖的，避免重复评估与重复入库。
                    seen = {k for p in candidates if (k := _source_key(p))}
                    added = 0
                    for p in epmc["_candidates"]:
                        k = _source_key(p)
                        if k and k in seen:
                            continue
                        if k:
                            seen.add(k)
                        candidates.append(p)
                        added += 1
                    searched["europepmc"] = {
                        "status": epmc["status"],
                        "hit_count": epmc["hit_count"],
                        "candidates": epmc["candidates"],
                        "added": added,
                    }
                    # 分母口径：把 EPMC 追加数计入候选总数，日志/看板才反映真实池大小
                    searched["candidates"] += added

                existing_ids = _zotero_existing_ids()
                candidates, inc_stat = _filter_incremental(
                    candidates, args.recent_days, existing_ids)
                searched["incremental"] = inc_stat
                log(f"  增量过滤：保留 {inc_stat['kept']} / {searched['candidates']} 篇"
                    f"（窗口 {inc_stat['window_days']} 天"
                    f"{'，已放宽' if inc_stat['relaxed'] else ''}，"
                    f"Zotero 已在库剔除 {inc_stat['dropped_in_zotero']}）")

                # PubScholar 小球藻中文专项：Playwright 无头检索，结果多为中文期刊。
                # 中文论文 date 常只有年份精度，过不了「近 N 天」过滤，故在增量过滤
                # 之后单独做 Zotero 去重再追加——只补新条目，不干扰上面的主路逻辑。
                if args.pubscholar:
                    pub = run_pubscholar()
                    pub_added = 0
                    seen_pub = {k for p in candidates if (k := _source_key(p))}
                    for p in pub["_candidates"]:
                        k = _source_key(p)
                        if not k or k in seen_pub or k in existing_ids:
                            continue
                        seen_pub.add(k)
                        candidates.append(p)
                        pub_added += 1
                    searched["pubscholar"] = {
                        "status": pub["status"],
                        "hit_count": pub["hit_count"],
                        "candidates": pub["candidates"],
                        "added": pub_added,
                    }
                    searched["candidates"] += pub_added
                    log(f"  PubScholar 中文专项：命中 {pub['hit_count']}，"
                        f"新增 {pub_added} 篇（去重后）")

            # 候选全局去重（PMID/DOI/PMCID）：不同关键词批次可能捞到同一篇，
            # 早于评估执行，避免重复评估、Top 重复、Zotero 重复入库。
            candidates, dedup_stat = _dedup_candidates(candidates)
            searched["dedup"] = dedup_stat
            if dedup_stat["removed"]:
                log(f"  ▸ 候选去重（PMID/DOI）：{dedup_stat['before']} → "
                    f"{dedup_stat['after']} 篇，剔除 {dedup_stat['removed']} 篇重复"
                    f"（{', '.join(d['dropped'] for d in dedup_stat['duplicates'][:5])}）")
            else:
                log(f"  ▸ 候选去重（PMID/DOI）：无重复，{len(candidates)} 篇")

            # P2-4：候选定稿后导出标识，供 19:40 的 harvest 前置去重（当天有效）
            _export_shared_seen_ids(candidates)

            # 思考型环节：逐篇评估 → 精选 → 日报
            state["search"] = searched
            if args.focus_chlorella:
                log("  精选焦点：小球藻 keep 优先（不足时用其他 keep 补足）")
            if args.prefer_english:
                log("  精选焦点：英文文献优先于中文（中文仍照常评估入库，仅 Top 排序靠后）")
            state["eval"] = _eval_and_report(
                candidates, top_limit=TOP_LIMIT,
                focus_chlorella=args.focus_chlorella,
                prefer_english=args.prefer_english)

            # ingest：评估后才入库（评估过程可能已 warm Ollama）
            if candidates:
                ingested = _ingest()
                state["eval"]["ingested"] = ingested
        except FileNotFoundError:
            log(f"  ✗ 雷达配置不存在: {RADAR_JSON}")
            state["search"] = {"status": "error", "error": "radar.json missing"}
        except Exception as e:
            log(f"  ✗ 检索环节异常: {e}")
            state["search"] = {"status": "error", "error": str(e)}
    else:
        state["search"] = {"status": "skipped", "reason": "dry-run"}
        state["eval"] = {"status": "skipped", "reason": "dry-run"}

    # 汇总：健康状态 + 检索状态 + 评估精选压成一行业
    h = state["health"]["status"]
    s = state.get("search", {}).get("status", "?")
    e = state.get("eval", {})
    top_n = len(e.get("top", []))
    keeps = e.get("keeps", 0)
    failed_kws = state.get("search", {}).get("failed_keywords", []) or []
    state["summary"] = (f"health={h}, search={s}, "
                        f"eval={e.get('status', '?')}(keep×{keeps}, top{top_n})")
    if failed_kws:
        # 检索有批次挂掉时，把补跑命令直接写进汇总与日报——否则失败关键词
        # 只存在 state.json 里，人看汇总行根本不知道今天少了哪些课题。
        rerun = "lit search " + " ".join(failed_kws[:6])
        state["summary"] += f"｜补跑: {rerun}{'…' if len(failed_kws) > 6 else ''}"
        log(f"  ⚠ 检索失败关键词 {len(failed_kws)} 个：{' '.join(failed_kws[:8])}"
            f"{'…' if len(failed_kws) > 8 else ''}")
        # 评估结果若为空，日报补一句补跑提示
        if not e.get("top"):
            _append_rerun_hint(failed_kws)
    save_state(state)
    log(f"汇总：{state['summary']}")
    log("done")
    # 退出码：健康异常/检索报错=1；Zotero 入库有失败=2（静默失败不再被结果码 0 掩盖）
    zr = e.get("zotero", {}) if isinstance(e, dict) else {}
    if zr.get("failed", 0) > 0:
        rc = 2
    elif h != "error" and s not in ("error",):
        rc = 0
    else:
        rc = 1
    if rc == 2:
        log(f"⚠ 退出码 2：Zotero 入库失败 {zr['failed']} 篇（已入失败队列，次日补入）")
    sys.exit(rc)


if __name__ == "__main__":
    main()
