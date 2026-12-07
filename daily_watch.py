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


def _bases() -> dict:
    """读 config.json 的 meta.bases 作为本机路径来源（单一事实来源）。

    2026-12-07 路径脱敏：本机绝对路径全部进 config.json 的 meta.bases，
    环境变量可覆盖；这里只取展开后的值，不再在本文件里写死路径。
    """
    import json as _json
    with (WORKBENCH / "config.json").open("r", encoding="utf-8") as f:
        cfg = _json.load(f)
    return paths.resolve_config(cfg)["meta"]["bases"]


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
TOP_LIMIT = 3
# 逐篇评估上限：12 关键词 × 4 条 = 48 候选，全评 ~20 分钟太重；
# 按关键词多样性截断（每词至多 EVAL_PER_KW 篇），覆盖全部课题方向
EVAL_PER_KW = 2
EVAL_MAX = 24
# 评估全局预算：litlib._post 单篇 HTTP 超时 600s，若 Ollama 换驻模型时
# 某篇卡满，24 篇可拖到 40min+。分片评估，超预算即停，日报注明已评 X/Y。
EVAL_BUDGET_S = 1500   # 25min
EVAL_CHUNK = 6         # 每段 6 篇，段间检查已用时间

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
    if note:
        report += [note, ""]
    report += [
              f"候选 {judged_n} 篇（近 3 年，雷达关键词）｜"
              f"keep={keeps_n} skip={skips_n} unsure={unsure_n}", "",
              "评估模型 gemma3:4b（本地 CPU，逐篇判断）；"
              "novelty 必须有摘要原文支撑，脑补一律标'摘要未涉及'。",
              f"Zotero 同步：成功 {zotero['ok']} / 失败 {zotero['failed']} / "
              f"跳过 {zotero['skipped']}（分类「文献雷达」）", ""]
    for i, p in enumerate(top, 1):
        j = p.get("judgment", {}) if isinstance(p, dict) else {}
        report += [
            f"## {i}. {p.get('title', '无标题') if isinstance(p, dict) else str(p)}",
            f"- **来源**: {p.get('source', '无来源') if isinstance(p, dict) else ''} ｜ "
            f"**日期**: {p.get('dates', '未标注') if isinstance(p, dict) else ''}",
            f"- **判定**: {j.get('verdict', '?').upper()} ｜ "
            f"**耗时**: {j.get('elapsed_s', '?')}s",
            f"- **创新点**: {j.get('novelty', '—')}",
            f"- **证据原文**: {j.get('evidence', '—')}",
            f"- **短板**: {j.get('detractor', '—')}",
            f"- **理由**: {j.get('why', '—')}",
        ]
        ft = p.get("fulltext") or {} if isinstance(p, dict) else {}
        if isinstance(ft, dict) and ft.get("ok"):
            report.append(f"- **全文**: `{ft['path']}`（{ft['chars']} 字符，"
                          f"入库副本 inbox/{Path(ft['inbox_path']).name}）")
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


def _eval_and_report(candidates: list[dict], top_limit: int = 3) -> dict:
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

    log(f"  ▸ 逐篇评估 {len(candidates)} 篇（gemma3:4b，约 {len(candidates) * 25}s，预算 {EVAL_BUDGET_S}s）")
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
        top = paper_eval.pick_top(judged, limit=top_limit)
    except Exception as e:
        log(f"  ✗ 精选失败: {str(e)[:120]}")
        top = []
    log(f"  精选 Top{len(top)}")

    # 全文获取：Top3 逐篇抓 EBI 全文（PMC 直链被反爬，EBI REST 可达）
    try:
        import paper_fetch
    except Exception as e:
        log(f"  ⚠ paper_fetch 导入失败，跳过全文获取: {e}")
        paper_fetch = None
    if paper_fetch:
        log(f"  ▸ 全文获取 {len(top)} 篇（EBI EuropePMC）")
        for p in top:
            src = p.get("source", "")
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
    # Top3 是精选重点（写思路笔记）；其余 keep 也入库但不写笔记，避免
    # 日报外论文丢失。unsure/skip 不入库。
    zotero_pool = [p for p in judged
                   if p.get("judgment", {}).get("verdict") == "keep"]
    log(f"  ▸ Zotero 归档 keep×{len(zotero_pool)}（Top{TOP_LIMIT} 重点+其余 keep）")
    zotero = {"ok": 0, "failed": 0, "skipped": 0, "notes": 0}
    try:
        zotero = _zotero_add(zotero_pool, note_only_top=top_limit)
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


def _zotero_add(top: list[dict], collection_key: str = "6EJMDI2M",
                note_only_top: int | None = None) -> dict:
    """把论文加入 Zotero「文献雷达」分类。

    top 是要入库的论文列表（通常是所有 keep）。
    note_only_top：只对前 N 篇写「评估思路」子笔记（N=top_limit 时只有
    Top3 写笔记，其余 keep 只入库不写笔记），None 表示全部写。
    走模块级 _mcp_call（subprocess 调 mcp_call.py）；Zotero 未启动时
    自动拉起，拉不起才降级 skipped，不阻塞主流程。
    """
    result = {"ok": 0, "failed": 0, "skipped": 0, "notes": 0}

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

    log(f"  ▸ Zotero 入库 {len(top)} 篇 → "
        f"{'文献雷达 > ' + today_str if target_key else '文献雷达'}"
        f"（分类内已有 {len(existing)} 个标识）")
    # 笔记写入限流：MCP 半死状态下 write_note 每篇白等 2×300s（重试上限），
    # 连续失败 3 次就停笔记环节——入库照常，不再为每篇笔记耗掉十分钟。
    note_fails = 0
    NOTE_FAIL_LIMIT = 3
    for idx, p in enumerate(top):
        ident = _source_to_identifier(p.get("source", ""))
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
                log(f"    ✓ {ident} → {status}")
                # 「思路」作为子笔记挂到论文条目下（只给重点 Top N 写，控制笔记量）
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
                result["failed"] += 1
                log(f"    ✗ {ident} → {status}")
        except Exception as e:
            result["failed"] += 1
            log(f"    ✗ {ident}: {str(e)[:80]}")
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
    note = [
        f"# 评估思路 · {today}",
        "",
        f"**判定**: {j.get('verdict', '?').upper()}（gemma3:4b 逐篇评估）",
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
        f"全文: {(paper.get('fulltext') or {}).get('path', '未获取')}",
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


def run_firebridge(keywords: list[str], size: int,
                   from_date: str | None = None,
                   sort: str = "date_desc") -> dict:
    """分批调 firebridge search（近 3 年 + date_desc），返回结构化候选 + 原文入库。"""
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
        try:
            proc = subprocess.run(
                [str(VENV_PY), "firebridge.py", "search", *batch,
                 "--limit", str(size), *extra],
                cwd=str(LITERATURE / "scripts"),
                capture_output=True, text=True, timeout=600, encoding="utf-8",
            )
            if proc.returncode == 0:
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
                failed_keywords += batch   # 本批全挂，关键词留待补跑
                log(f"  ✗ 批次失败 rc={proc.returncode}: {proc.stderr.strip()[:200]}")
        except subprocess.TimeoutExpired:
            failed_keywords += batch
            log(f"  ✗ 批次超时（10 分钟），关键词留待补跑: {' '.join(batch)}")
        except Exception as e:
            failed_keywords += batch
            log(f"  ✗ 批次异常: {e}")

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
    """清理 30 天前的 daily_watch_*.log。

    计划任务每天一份日志，不清理一年积 365 个小文件。只删本前缀，
    不动 LOG_DIR 下其它任何文件。
    """
    import os as _os
    try:
        cutoff = time.time() - 30 * 86400
        for f in LOG_DIR.glob("daily_watch_*.log"):
            try:
                if f.is_file() and f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass    # 单个文件删不掉不阻塞主流程
    except Exception as e:
        log(f"  ⚠ 日志清理异常: {e}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="只体检不检索")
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
            # 近 3 年滚动窗（如 2023-12-06 至今），下推 firecrawl 服务端
            from_date = (datetime.datetime.now()
                         - datetime.timedelta(days=365 * WINDOW_YEARS)).strftime("%Y-%m-%d")
            log(f"  时间窗: {from_date} 至今（近 {WINDOW_YEARS} 年），排序 date_desc")

            searched = run_firebridge(keywords, size, from_date=from_date)
            candidates = searched.pop("_candidates", [])

            # 思考型环节：逐篇评估 → 精选 → 日报
            state["search"] = searched
            state["eval"] = _eval_and_report(candidates, top_limit=TOP_LIMIT)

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
    # 退出码：健康异常或检索报错时非零，便于任务计划程序标记失败
    rc = 0 if (h != "error" and s not in ("error",)) else 1
    sys.exit(rc)


if __name__ == "__main__":
    main()
