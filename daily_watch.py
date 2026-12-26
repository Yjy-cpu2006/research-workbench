"""daily_watch.py —— WorkBuddy 定时任务入口（每天 19:00 五参数自动化唤醒；12:00 裸跑已禁用）。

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

模块地图（R5 渐进式模块化，先外置内聚子系统，主入口保持薄 wrapper）：
    dw_prescreen.py   评估前轻量相关性预筛（R2）
    dw_review.py      评估侧人工复核账本与候选规则（R4）
    dw_telemetry.py   结构化遥测与回归预警（P4）
    harvest_http.py   统一 HTTP 韧性层与联系邮箱入口（P4 / R3）
"""
from __future__ import annotations

import argparse
import datetime
import json
import random
import subprocess
import sys
import time
from pathlib import Path

import paths
import harvest_http
import dw_prescreen
import dw_review
import dw_telemetry

WORKBENCH = paths.BASE
WORKBENCH_PY = WORKBENCH / "workbench.py"
STATE_DIR = WORKBENCH / "tasks_state"
# Zotero 入库失败队列：MCP 不可用时把待入库条目持久化，次日补入，避免静默丢失。
PENDING_ZOTERO = (STATE_DIR / "pending_zotero.json").resolve()
# Zotero「文献雷达」已有标识的本地缓存：MCP 不可用时仍能做前置去重，
# 避免 12-24 那轮「前置去重拉取失败 → 已在库论文重复评估」浪费 10 分钟 CPU。
ZOTERO_SEEN_IDS = (STATE_DIR / "zotero_seen_ids.json").resolve()
# 本轮是否已拉起过 Zotero（避免预热与入库阶段重复启动）
_ZOTERO_WARM_STARTED = False
# 进程互斥锁：两个 daily_watch 并行会交错写日志、覆盖 state、重复入库
# （12-21 13:35/13:44 实测两进程同时跑）。OS 级文件锁，进程退出自动释放。
LOCK_FILE = (STATE_DIR / "daily_watch.lock").resolve()
# P2-4 检索去重前置：daily_watch(19:00) 把当次候选标识导出，harvest(19:40) 只消费
# 当天文件，避免为同一批文献重复下载 PDF / 重复走网络检索。带日期防跨天误用。
SHARED_SEEN_IDS = (STATE_DIR / "shared_seen_ids.json").resolve()
# P4 结构化遥测：与 harvest_metrics.json 同构，保留 90 天，供回归预警与趋势对比
METRICS_FILE = (STATE_DIR / "daily_watch_metrics.json").resolve()


def _acquire_lock() -> object | None:
    """非阻塞获取进程锁；拿到返回锁句柄，拿不到返回 None。

    Windows 用 msvcrt.locking，POSIX 用 fcntl.flock；两者都是 OS 级锁，
    进程崩溃自动释放，不会留死锁。锁文件内容无所谓（只当锁对象用）。
    """
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        fh = open(LOCK_FILE, "w", encoding="utf-8")
    except OSError as e:
        log(f"  ⚠ 锁文件创建失败（放行不阻塞）: {str(e)[:80]}")
        return None
    try:
        import msvcrt
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        return fh
    except ImportError:
        try:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_NB | fcntl.LOCK_EX)
            return fh
        except (ImportError, OSError):
            fh.close()
            return None
    except OSError:
        fh.close()
        return None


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
    """写回待补入队列（保留最近 3 天，按 added 日期过滤）。

    原子写：先写临时文件再 os.replace 覆盖，两进程竞争也不会写坏 JSON
    （12-18 MCP down 时 12 篇 keep 全 Traceback 而队列为空，就是写坏/没写到）。
    """
    import datetime as _dt
    import os
    import tempfile
    cutoff = (_dt.date.today() - _dt.timedelta(days=3)).isoformat()
    warn_cut = (_dt.date.today() - _dt.timedelta(days=2)).isoformat()
    keep = [it for it in items if (it.get("added") or "")[:10] >= cutoff]
    expired = len(items) - len(keep)
    near_expiry = sum(1 for it in keep if (it.get("added") or "")[:10] <= warn_cut)
    if expired:
        log(f"  ⚠ 失败队列 {expired} 篇超 3 天保留期已过期，请检查 Zotero MCP 是否长期不可用")
    if near_expiry:
        log(f"  ⚠ 失败队列 {near_expiry} 篇已存 ≥2 天，若仍未补入将过期")
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        # 临时文件必须放目标同目录：os.replace 跨盘/跨卷会失败（EXDEV）
        fd, tmp = tempfile.mkstemp(dir=str(PENDING_ZOTERO.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"items": keep}, f, ensure_ascii=False, indent=2)
            os.replace(tmp, PENDING_ZOTERO)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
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


def _load_zotero_seen_cache() -> set[str]:
    """读本地 Zotero 标识缓存；损坏或缺失返回空集合，不阻断主流程。"""
    try:
        if not ZOTERO_SEEN_IDS.is_file():
            return set()
        d = json.loads(ZOTERO_SEEN_IDS.read_text(encoding="utf-8"))
        ids = d.get("ids", []) if isinstance(d, dict) else []
        return {str(v).strip().upper() for v in ids if str(v).strip()}
    except Exception:
        return set()


def _save_zotero_seen_cache(ids: set[str]) -> None:
    """原子写回 Zotero 标识缓存（同目录临时文件 + os.replace）。"""
    import os
    import tempfile
    try:
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(ZOTERO_SEEN_IDS.parent), suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump({"updated": datetime.date.today().isoformat(),
                           "count": len(ids), "ids": sorted(ids)},
                          f, ensure_ascii=False, indent=2)
            os.replace(tmp, ZOTERO_SEEN_IDS)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as e:
        log(f"  ⚠ Zotero 标识缓存写入失败（不阻断）: {str(e)[:80]}")


def _mcp_error_brief(raw: str, limit: int = 300) -> str:
    """从 MCP stderr/traceback 提取真正异常行，避免日志只留截断的 traceback 头。"""
    lines = [ln.strip() for ln in (raw or "").splitlines() if ln.strip()]
    if not lines:
        return "未知 MCP 错误"
    err_line = next((ln for ln in reversed(lines)
                     if ":" in ln and not ln.startswith("File ")), lines[-1])
    return (err_line or lines[-1])[:limit]


def _zotero_port_open() -> bool:
    """轻量探测 Zotero MCP 端口 23120（1s 超时，不启子进程）。"""
    import socket
    try:
        with socket.create_connection(("127.0.0.1", 23120), timeout=1):
            return True
    except OSError:
        return False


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

# 2026-12-22：MCP 熔断开关。Zotero 未启动/MCP 半死时，每次 _mcp_call 要耗掉
# 「3 次尝试 × 子进程超时 + 20/40s 退避」；实测一次运行因此从 20 分钟拖到 217 分钟。
# 只要有一次调用在 3 次尝试后仍以进程级失败告终，本轮后续调用直接快速失败，
# 由调用方的熔断（add_fails_streak / note_fails）落失败队列。每次运行开始复位。
#
# 2026-12-25 借鉴 GitHub 成熟项目加固（只提炼模式，不引入依赖）：
# - sony/gobreaker：OPEN → 冷却 → HALF_OPEN 单次探测 → CLOSED/重新 OPEN，
#   修复「旧版 OPEN 后本轮永不恢复，Zotero 冷启动完成也只能等次日」；
# - jd/tenacity wait_exponential_jitter：有上限的指数退避 + 抖动，避免并发任务同步重试；
# - blazickjp/arxiv-mcp-server ARXIV_MAX_TOTAL_TIME：单次调用总预算封顶，
#   连接/读超时与总耗时分层，杜绝无界等待。
_MCP_DOWN = False
_MCP_OPENED_AT = 0.0
_MCP_HALF_OPEN_PROBE = False
MCP_OPEN_TIMEOUT_S = 180.0   # OPEN 冷却 180s 后允许 1 次半开探测
MCP_CALL_BUDGET_S = 160.0    # 单次 _mcp_call 总预算，含重试与退避
MCP_BACKOFF_MAX_S = 60.0     # 单次退避上限


def _reset_mcp_breaker() -> None:
    """每轮开始复位 MCP 熔断：上一轮的故障不该拖累这一轮。"""
    global _MCP_DOWN, _MCP_OPENED_AT, _MCP_HALF_OPEN_PROBE
    _MCP_DOWN = False
    _MCP_OPENED_AT = 0.0
    _MCP_HALF_OPEN_PROBE = False


def _mcp_breaker_allow_probe() -> bool:
    """OPEN 冷却期满后放行 1 次 HALF_OPEN 探测（gobreaker MaxRequests=1）。"""
    global _MCP_HALF_OPEN_PROBE
    if not _MCP_DOWN:
        return True
    if _MCP_HALF_OPEN_PROBE:
        return False
    if _MCP_OPENED_AT and (time.monotonic() - _MCP_OPENED_AT) >= MCP_OPEN_TIMEOUT_S:
        _MCP_HALF_OPEN_PROBE = True
        log("  ▸ MCP 熔断冷却期满，放行 1 次半开探测")
        return True
    return False


def _mcp_backoff(attempt: int) -> float:
    """指数退避 + 抖动（tenacity wait_exponential_jitter），上限 60s。"""
    return min(MCP_BACKOFF_MAX_S, 20.0 * (2 ** attempt) + random.uniform(0, 5))

# 分批大小：未认证 firecrawl 串行调用，一批太多容易触发限流
BATCH = 6
# 近 3 年：滚动窗口（今天往前 3 年），下推 firecrawl 服务端过滤
WINDOW_YEARS = 3
TOP_LIMIT = 5
# 逐篇评估上限（P4-R2）：本机可用内存约 5.4GB，单篇 Ollama 评估 17-20s，
# 25 篇耗 7m23s（占整轮约 47%）。不并发推理，改为轻量词面预筛 + 多样性保底，
# 把送进模型的候选压到 <=20 篇；每关键词保底 1 篇，覆盖全部课题方向。
EVAL_PER_KW = 2
EVAL_MAX = 20
# 评估全局预算：litlib._post 单篇 HTTP 超时 600s，若 Ollama 换驻模型时
# 某篇卡满，36 篇可拖到 60min+。分片评估，超预算即停，日报注明已评 X/Y。
EVAL_BUDGET_S = 2400   # 40min
EVAL_CHUNK = 6         # 每段 6 篇，段间检查已用时间
# 全文获取预算：多数论文非 OA 无 PMCID（数据源限制），偶有 EBI 500 会
# 退避 48s+超时 90s，单篇可卡 160s。设总预算防 5 篇全卡拖垮整轮。
FULLTEXT_BUDGET_S = 300  # 5min

# StudyLab 工具模块（paper_eval / paper_fetch）所在目录：
# paper_fetch 依赖 defusedxml，系统 Python 与 StudyLab venv 都已安装
sys.path.insert(0, str(LITERATURE / "scripts"))


def _model_label() -> str:
    """从 paper_eval.EVAL_MODEL 派生展示标签（单一来源，换模型只改 litlib）。

    openscience/qwen3-4b-nothink-ctx-20480 → qwen3-4b-nothink-ctx-20480
    导入失败（StudyLab venv 缺失等）降级为通用「本地 LLM」，不阻塞主流程。
    """
    try:
        import paper_eval
        return paper_eval.EVAL_MODEL.split("/")[-1]
    except Exception:
        return "本地 LLM"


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
    z_imported, z_exists = zotero.get("imported", 0), zotero.get("exists", 0)
    z_outage, z_queued = bool(zotero.get("outage")), zotero.get("queued", 0)
    if z_outage or z_failed > 0:
        queue_hint = (f"Zotero MCP 不可用，{z_queued} 篇已入失败队列，"
                      "可用 --flush-pending 补入；" if z_outage
                      else "失败条目已写入失败队列，次日自动补入；")
        report += [
            f"> ⚠️ **入库异常**：成功 {z_ok} / 失败 {z_failed} / 跳过 {z_skipped}"
            + (f" / 队列 {z_queued} 篇" if z_queued else "") + "。"
            + queue_hint + "请留意 Zotero MCP 状态。", ""]
    elif z_ok == 0 and z_skipped == 0:
        report += ["> ⚠️ **今日无入库**：成功 0 / 失败 0 / 跳过 0，请检查检索是否有 keep。", ""]
    else:
        # 12-25 实测：ok 含 exists（已在库去重命中），旧横幅「成功 10」会掩盖
        #「真实新增 0」。把 imported 与 exists 拆开，避免"今天有没有新文献"误读。
        detail = (f"真实新增 {z_imported} / 已在库 {z_exists} / "
                  f"失败 {z_failed} / 跳过 {z_skipped}")
        if z_imported == 0 and z_exists > 0:
            report += [f"> ⚠️ **今日无真实新增**：{detail}（本轮 keep 均已在库，去重命中）。", ""]
        else:
            report += [f"> ✅ **入库正常**：{detail}。", ""]
    if note:
        report += [note, ""]
    report += [
              f"候选 {judged_n} 篇（近 3 年，雷达关键词）｜"
              f"keep={keeps_n} skip={skips_n} unsure={unsure_n}", "",
              f"评估模型 {_model_label()}（本地 CPU，逐篇判断）；"
              "novelty 必须有摘要原文支撑，脑补一律标'摘要未涉及'。",
              f"Zotero 同步：成功 {zotero['ok']}（真实新增 {z_imported} / 已在库 {z_exists}）/ "
              f"失败 {zotero['failed']} / 跳过 {zotero['skipped']}"
              "（入库「文献雷达 > 日期」+ 主题子分类）", "",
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

    report += ["---",
               "评估误判反馈：`python daily_watch.py --review-ident <DOI> "
               "--review-decision keep|skip --review-reason \"原因\"`"
               "（写 tasks_state/eval_review.jsonl；>=3 篇不同文献同类原因才生成候选规则，不自动改词表）", ""]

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


def _eval_and_report(candidates: list[dict], top_limit: int = 3,
                     focus_chlorella: bool = False,
                     prefer_english: bool = False,
                     note: str | None = None) -> dict:
    """逐篇评估 → 精选 → 写日报。这是「思考型」环节。

    每条退出路径都调 _write_report：任一环节崩了日报仍落盘，
    status 字段区分「没捞到 / 评估崩了 / 拉不起模型」三种情形。
    note 用于透传检索阶段的降级提示（如 OpenAlex 429 失败词），
    避免日报在候选不足时仍显示绿灯。
    """
    _empty = {"ok": 0, "failed": 0, "skipped": 0, "notes": 0}

    def _merge_note(extra: str | None) -> str | None:
        if note and extra:
            return note + "\n\n" + extra
        return note or extra
    if not candidates:
        log("  候选池为空，跳过评估")
        # 仍写一份空日报，让"今天没捞到东西"有记录可查，而不是静默无产出
        _write_report([], 0, 0, 0, 0, _empty,
                      note=_merge_note("今日无候选——检索未捞到文献。"))
        return {"status": "skipped", "candidates": 0, "top": []}

    # 候选上限（P4-R2）：轻量词面预筛 + 每 _query 保底 1 篇，
    # 避免按日期纯截断把高相关候选挤掉，同时把评估耗时压到 <=20 篇
    candidates, prescreen_stat = dw_prescreen.prescreen(
        candidates, EVAL_MAX, focus_chlorella=focus_chlorella)
    if prescreen_stat["applied"]:
        log(f"  候选 {prescreen_stat['in']} 篇 > 上限 {EVAL_MAX}，"
            f"预筛剔 {prescreen_stat['dropped']} 篇（按课题多样性保底），"
            f"截断后评估 {len(candidates)} 篇")
    else:
        log(f"  候选 {len(candidates)} 篇 <= 上限 {EVAL_MAX}，全量评估")

    sys.path.insert(0, str(LITERATURE / "scripts"))
    try:
        import paper_eval
    except Exception as e:
        log(f"  ✗ paper_eval 导入失败: {e}")
        _write_report([], len(candidates), 0, 0, 0, _empty,
                      note=_merge_note(f"评估未进行：paper_eval 导入失败（{str(e)[:80]}）。"))
        return {"status": "error", "candidates": len(candidates), "top": []}

    if not _ensure_ollama():
        log("  ✗ Ollama 离线，评估跳过（候选已落 inbox，可手动 lit ingest）")
        _write_report([], len(candidates), 0, 0, 0, _empty,
                      note=_merge_note("评估未进行：Ollama 离线，候选已落 inbox，可手动 lit ingest。"))
        return {"status": "ollama_offline", "candidates": len(candidates), "top": []}

    # _ensure_ollama 用 5s 窗口探测 + 最多 60s 拉起；litlib.ollama_alive 只试 3s。
    # Ollama 冷启动换驻模型的间隙，本侧探到在线、litlib 侧可能恰不可达——
    # 这时逐篇评估会被 litlib._post 的 600s HTTP 超时慢慢烤。再探一次，
    # 不可达就降级，不拿整轮评估时间赌换驻窗口。
    probe = getattr(getattr(paper_eval, "L", None), "ollama_alive", None)
    if probe is not None and not probe():
        log("  ⚠ Ollama 在线但 litlib 探测失败（可能正在换驻模型），评估跳过")
        _write_report([], len(candidates), 0, 0, 0, _empty,
                      note=_merge_note("评估未进行：Ollama 正在换驻模型，候选已落 inbox，可稍后手动 lit ingest。"))
        return {"status": "ollama_offline", "candidates": len(candidates), "top": []}

    log(f"  ▸ 逐篇评估 {len(candidates)} 篇（{_model_label()}，约 {len(candidates) * 25}s，预算 {EVAL_BUDGET_S}s）")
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
            if not _fulltext_usable(r):
                r = {"ok": False,
                     "error": f"获取结果不可用（错误页或过短：{r.get('chars', '?')} 字符）"}
            p["fulltext"] = r
            if r.get("ok"):
                log(f"    ✓ {src} → {r['chars']} 字符  {r['path']}")
                continue
            # EBI 失败（HTTP 500/超时，连续 5 天）且有 DOI：firecrawl 兜底抓
            # DOI 页面题录，OA 论文也不空手而归（DESIGN.md FR-4）。
            doi = (p.get("doi") or "").strip()
            if doi and hasattr(paper_fetch, "_fetch_firecrawl_fallback"):
                try:
                    fb = paper_fetch._fetch_firecrawl_fallback("doi:" + doi, p)
                    if _fulltext_usable(fb):
                        fb["is_metadata_only"] = True
                        p["fulltext"] = fb
                        log(f"    ✓ {src} → EBI 失败，firecrawl 兜底题录 "
                            f"{fb['chars']} 字符  {fb['path']}")
                        continue
                except Exception as fe:
                    log(f"    ⚠ {src}: firecrawl 兜底也失败: {str(fe)[:80]}")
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

    _write_report(top, len(judged), keeps_n, skips_n, unsure_n, zotero, note=note)
    return {"status": "ok", "candidates": len(judged),
            "keeps": keeps_n, "skips": skips_n, "unsure": unsure_n,
            "prescreen": prescreen_stat, "eval_truncated": eval_truncated,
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
    """探测 Zotero MCP 23120 是否在线（端口先筛，再做 get_libraries 只读探测）。"""
    if not _zotero_port_open():
        return False
    try:
        _mcp_call("get_libraries", {}, retries=0)
        return True
    except Exception:
        return False


def _start_zotero() -> bool:
    """启动 Zotero 桌面端（不依赖 09:55 的 DailyPaper-Zotero-Start 任务）。"""
    global _ZOTERO_WARM_STARTED
    if not ZOTERO_EXE.is_file():
        log(f"  ✗ 找不到 Zotero: {ZOTERO_EXE}")
        return False
    try:
        subprocess.Popen([str(ZOTERO_EXE)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _ZOTERO_WARM_STARTED = True
        return True
    except Exception as e:
        log(f"  ✗ 启动 Zotero 失败: {e}")
        return False


def _warm_zotero_if_down() -> None:
    """检索阶段开始前预热 Zotero：借评估的 10+ 分钟覆盖 MCP 插件冷启动。

    12-24 实测：Zotero 19:15:42 启动，19:40:55 体检仍 down，数小时后才就绪；
    固定 120s 等待窗口注定失败。提前启动一次（不新增常驻服务、不注册自启），
    让检索与评估自然成为冷启动缓冲期。异常一律吞掉，不阻断主流程。
    """
    global _ZOTERO_WARM_STARTED
    try:
        if _ZOTERO_WARM_STARTED or _zotero_running():
            return
        log("  ▸ 提前预热 Zotero（借检索/评估窗口等 MCP 插件就绪）")
        if _start_zotero():
            _ZOTERO_WARM_STARTED = True
    except Exception as e:
        log(f"  ⚠ Zotero 预热异常（不阻断）: {type(e).__name__}: {str(e)[:80]}")


# _ZOTERO_MCP_CALL 与 ZOTERO_EXE 在文件头部随 bases 一起定义


def _mcp_call(name: str, args: dict, retries: int = 2) -> dict:
    """经 mcp_call.py 调 Zotero MCP。偶发慢（urllib 60s 超时）自动退避重试。

    退避与 paper_fetch._get 的 8/16/24s 同构——线性增长而非固定 20s，
    给 MCP 服务端更多恢复时间。retries 默认 2（共 3 次尝试）。

    2026-12-22 加固：
    - 子进程超时 300s → 120s（内层 urllib 超时就是 60s，300s 只会让半死状态
      每次白等 5 分钟）；
    - 进程级失败耗尽重试后置 _MCP_DOWN，本轮后续调用快速失败，交给调用方
      的熔断把条目落进失败队列（避免整轮被 8 篇 × 16 分钟拖成小时级）。

    2026-12-25（GitHub 模式借鉴）：
    - OPEN 冷却 180s 后放行 1 次 HALF_OPEN 探测，成功即恢复（gobreaker）；
    - 退避改为有上限的指数抖动，单次调用总预算 160s 封顶（tenacity / arxiv-mcp-server）。
    """
    global _MCP_DOWN, _MCP_OPENED_AT, _MCP_HALF_OPEN_PROBE
    half_open = False
    if _MCP_DOWN:
        if not _mcp_breaker_allow_probe():
            raise RuntimeError("MCP 本轮已熔断（前一次调用耗尽重试），跳过后续调用")
        half_open = True
    attempts = 1 if half_open else retries + 1
    t0 = time.monotonic()
    last: Exception | None = None
    trip = False
    for attempt in range(attempts):
        remain = MCP_CALL_BUDGET_S - (time.monotonic() - t0)
        if remain <= 5:
            last = RuntimeError("MCP 调用总预算耗尽")
            trip = True
            break
        timeout = min(120, int(remain))
        try:
            proc = subprocess.run(
                [str(WB_PY), str(_ZOTERO_MCP_CALL), name, json.dumps(args)],
                capture_output=True, text=True, timeout=timeout, encoding="utf-8",
            )
        except subprocess.TimeoutExpired:
            last = RuntimeError(f"MCP 子进程超时（{timeout}s）")
            trip = True
        else:
            if proc.returncode != 0:
                # mcp_call.py 零异常处理：HTTPError/连接拒绝全以 traceback 进 stderr。
                # 只截前 300 字往往只剩 traceback 头，改提真正异常行。
                last = RuntimeError(_mcp_error_brief(proc.stderr or proc.stdout))
                trip = True
            else:
                try:
                    result = json.loads(proc.stdout)
                except ValueError as e:
                    # mcp_call.py 的 SSE 拼接缺陷：无 data 行 / 多事件粘连 / 200 HTML
                    # 都会让 stdout 不是单个合法 JSON。视为一次失败，退避重试；
                    # 沿用旧语义：非 JSON 不触发熔断。
                    last = RuntimeError("MCP 返回非 JSON: " + str(e)[:120])
                    trip = False
                else:
                    if half_open:
                        _MCP_HALF_OPEN_PROBE = False
                        _MCP_DOWN = False
                        log("  ✓ MCP 半开探测成功，熔断恢复")
                    return result
        if half_open or attempt == attempts - 1:
            break
        wait = _mcp_backoff(attempt)
        if (time.monotonic() - t0) + wait >= MCP_CALL_BUDGET_S:
            break
        time.sleep(wait)
    if half_open:
        _MCP_HALF_OPEN_PROBE = False
        _MCP_OPENED_AT = time.monotonic()
        log(f"  ✗ MCP 半开探测失败，重新熔断: {str(last)[:80]}")
    elif trip and last is not None:
        _MCP_DOWN = True
        _MCP_OPENED_AT = time.monotonic()
    raise last or RuntimeError("MCP 调用失败（原因未知）")


def _zotero_tree_identifiers(collection_key: str = "6EJMDI2M") -> tuple[set[str], int, int]:
    """递归拉取 Zotero 分类树（含日期/主题/方向子分类）的 DOI/PMID/PMCID。

    2026-12-25 实测：父分类 6EJMDI2M 直接条目仅 94 条 / 97 标识，而整棵子树
    有 67 个分类 / 1108 条 / 355 标识；只读父分类会让已归入子分类的老论文
    逃过前置去重，被重复评估约 10 分钟且入库时全返回 exists。
    限制深度 3 / 最多 160 次调用（12-25 实测全树 67 类 ≈134 次、23s；
    旧上限 80 次会在第 40 类截断，漏掉后 27 类），异常不阻断。
    """
    seen: set[str] = set()
    idents: set[str] = set()
    items_total = 0
    calls = 0

    def _walk(key: str, depth: int) -> None:
        nonlocal items_total, calls
        if key in seen or depth > 3 or calls >= 160:
            return
        seen.add(key)
        try:
            r = _mcp_call("get_collection_items", {"collectionKey": key, "limit": 500})
            calls += 1
            content = (r.get("result", {}) or {}).get("content") or [{}]
            text = content[0].get("text", "[]") if content else "[]"
            if not isinstance(text, str):
                log(f"  ⚠ 去重响应结构异常（text 非 str: {type(text).__name__}），退化为 skipExisting")
                items: list = []
            else:
                items = json.loads(text)
            if not isinstance(items, list):
                items = []
            items_total += len(items)
            for it in items:
                if not isinstance(it, dict):
                    continue
                for k in ("DOI", "PMID", "PMCID"):
                    v = (it.get(k) or "").strip().upper()
                    if v:
                        idents.add(v)
            rs = _mcp_call("get_subcollections", {"collectionKey": key})
            calls += 1
            subs = json.loads((rs.get("result", {}) or {}).get("content", [{}])[0].get("text", "[]"))
            if isinstance(subs, list):
                for s in subs:
                    if isinstance(s, dict) and s.get("key"):
                        _walk(s["key"], depth + 1)
        except Exception:
            # 单个子分类失败不拖垮整体；父分类已采到的标识保留
            pass

    _walk(collection_key, 0)
    return idents, len(seen), items_total


def _zotero_existing_ids(collection_key: str = "6EJMDI2M") -> set[str]:
    """拉取 Zotero 分类树现有 DOI/PMID/PMCID（大写），供检索阶段前置去重。
    成功时刷新本地缓存；失败退回缓存（而非空集合），避免 MCP down 时重复评估
    已在库论文。缓存为空则退化为入库时去重兜底，不阻塞主流程。
    """
    cached = _load_zotero_seen_cache()
    try:
        existing, n_cols, n_items = _zotero_tree_identifiers(collection_key)
        if existing:
            _save_zotero_seen_cache(existing)
            log(f"  ▸ 前置去重：Zotero 分类树 {n_cols} 类 / {n_items} 条 → "
                f"{len(existing)} 个标识（本地缓存已刷新）")
            return existing
        log(f"  ⚠ 前置去重拉取为空，改用本地缓存 {len(cached)} 个标识")
        return cached
    except Exception as e:
        log(f"  ⚠ 前置去重拉取失败，改用本地缓存 {len(cached)} 个标识: {_mcp_error_brief(str(e), 160)}")
        return cached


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
    # outage/queued 让日报与退出码能区分「MCP 整体不可用」与「本来无入库」，
    # 避免 12-24 那种 ok=0/failed=0/skipped=13 却打绿灯、rc=0 的静默降级。
    result = {"ok": 0, "imported": 0, "exists": 0, "failed": 0, "skipped": 0,
              "notes": 0, "topics": 0, "outage": False, "queued": 0}
    _reset_mcp_breaker()   # 熔断状态按「一次入库流程」为界，不跨轮/不跨用例残留

    def _enqueue_all(reason: str) -> None:
        """MCP 整体不可用：未入库的 keep 落失败队列，标记 outage（不静默丢失）。

        用本地标识缓存先剔除已在库条目，避免像 12-24 那样把 13 篇已存在文献
        重复入队、次日补入时再逐条返回 exists 的空转。
        """
        pending = _pending_load()
        known = _load_zotero_seen_cache()
        n = 0
        for p in top:
            ident = p.get("ident") or _source_to_identifier(p.get("source", ""))
            if not ident:
                continue
            val = ident.split(":", 1)[1].strip().upper()
            if val in known:
                continue
            before = len(pending)
            _pending_enqueue(pending, ident, p)
            n += len(pending) - before
        _pending_save(pending)
        result["outage"] = True
        result["queued"] += n
        log(f"  ⚠ {reason}：{n} 篇 keep 已入失败队列（可用 --flush-pending 补入）")

    if not _ZOTERO_MCP_CALL.is_file():
        log(f"  ✗ 找不到 Zotero MCP 调用脚本: {_ZOTERO_MCP_CALL}")
        _enqueue_all("MCP 脚本缺失")
        result["skipped"] = len(top)
        return result
    if not _zotero_running():
        # Zotero 未启动：预热阶段可能已拉起过一次，避免重复 Popen
        if not _ZOTERO_WARM_STARTED:
            log("  ▸ Zotero 未启动，尝试拉起...")
            launched = _start_zotero()
        else:
            launched = True
        # 自适应等待：12-24 实测冷启动 + MCP 插件就绪 >25 分钟，旧 120s 过短；
        # 放宽到 300s（60×5s），借前面检索/评估时间可显著缩短实际等待。
        if launched:
            for i in range(60):
                time.sleep(5)
                if _zotero_running():
                    log(f"  ✓ Zotero 已就绪（等待 {(i + 1) * 5}s）")
                    break
            else:
                log("  ✗ Zotero 拉起后 300s 仍不可用，跳过入库")
                _enqueue_all("Zotero 拉起超时")
                result["skipped"] = len(top)
                return result
        else:
            log("  ✗ Zotero 拉起失败，跳过入库")
            _enqueue_all("Zotero 拉起失败")
            result["skipped"] = len(top)
            return result

    # 前置去重：拉分类现有 DOI/PMID，add 前比对，防重复导入
    #（add_by_identifier 的 skipExisting 在连续调用时不可靠，实测会产生重复条目）
    existing: set[str] = set()
    try:
        existing, n_cols, n_items = _zotero_tree_identifiers(collection_key)
        if existing:
            _save_zotero_seen_cache(existing)
            log(f"  ▸ 分类树去重：{n_cols} 类 / {n_items} 条 → {len(existing)} 个标识")
    except Exception as e:
        existing = _load_zotero_seen_cache()
        log(f"  ⚠ 去重拉取失败，改用本地缓存 {len(existing)} 个标识 + skipExisting: "
            f"{_mcp_error_brief(str(e), 160)}")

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
            # 12-25 12:00 轮实测：这里原只加 ok 不加 exists，导致
            #「ok=4 / imported=0 / exists=0」既非新增也非已在库，日报误打绿灯。
            result["ok"] += 1
            result["exists"] += 1
            _pending_remove(pending, ident)  # 队列条目确认已在库，移出队列
            log(f"    = {ident} → 已在库中，跳过")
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
                if status == "imported":
                    result["imported"] += 1
                else:
                    result["exists"] += 1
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
                    result["imported"] += 1   # 兜底建条目属于真实新增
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
        f"**判定**: {j.get('verdict', '?').upper()}（{_model_label()} 逐篇评估）",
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
    http_stat = {"ok": 0, "429": 0, "error": 0}
    budget_out = False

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

    # P4：复用 P3-1 的统一 HTTP 韧性层（标准库，零新增依赖），对齐 OpenAlex
    # 官方 429 语义：读 Retry-After / reason，指数退避抖动，按 host 自适应限速
    # 与熔断。12-25 12:00 轮裸 urlopen + 固定 2s 重试导致 10 词中 7 词 429。
    for kw in keywords:
        if budget_out:
            failed_keywords.append(kw)
            continue
        params = {
            "search": kw,
            # 上界卡到今天：OpenAlex 有预印本提前标注未来 publication_date（实测 2027）
            # 的脏数据，下推服务端过滤，避免日报出现未来日期。
            "filter": (f"from_publication_date:{frm},"
                       f"to_publication_date:{datetime.date.today().isoformat()}"),
            "sort": "publication_date:desc",
            "per-page": str(size),
            "select": "id,doi,ids,title,display_name,publication_date,"
                      "authorships,abstract_inverted_index",  # OpenAlex 官方最佳实践
            "mailto": harvest_http._contact_email(),  # 环境变量统一入口；默认占位
        }
        url = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
        data = None
        last_err = ""
        try:
            raw = harvest_http.fetch(url, timeout=20, connect_timeout=6, retries=2,
                                     policy=harvest_http.POLICY)
            data = json.loads(raw.decode("utf-8"))
            http_stat["ok"] += 1
        except harvest_http.FetchError as e:
            if e.status == 429:
                http_stat["429"] += 1
            else:
                http_stat["error"] += 1
            last_err = f"{e.reason}" + (f"（Retry-After={e.retry_after:.0f}s）"
                                        if e.retry_after else "")
            # 当日预算耗尽 / host 已熔断：剩余关键词不再逐词白试，如实记入失败词
            if e.reason in ("daily_budget",) or str(e.reason).startswith("cooldown:"):
                budget_out = True
                log(f"  ⚠ OpenAlex 限流熔断（{e.reason}），剩余关键词跳过")
        except Exception as e:
            http_stat["error"] += 1
            last_err = f"{type(e).__name__}: {str(e)[:100]}"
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
            "failed_keywords": failed_keywords,
            "http": http_stat}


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


# --- P4 结构化遥测与回归预警（薄 wrapper，实现见 dw_telemetry.py）-----------------

def _metrics_record(state: dict, duration_s: float) -> dict:
    return dw_telemetry.metrics_record(state, duration_s)


def _append_metrics(state: dict, duration_s: float) -> list[str]:
    """注入当前 METRICS_FILE 与 log，保持既有单测 patch 口径不变。"""
    return dw_telemetry.append_metrics(state, duration_s, METRICS_FILE,
                                       datetime.date.today(), log)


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
    ap.add_argument("--flush-pending", action="store_true",
                    help="只补入 pending_zotero.json 失败队列，不跑检索/评估/日报")
    ap.add_argument("--review-ident", metavar="DOI/PMID",
                    help="登记评估误判的文献标识（写 eval_review.jsonl）")
    ap.add_argument("--review-decision", choices=["keep", "skip", "unsure"],
                    help="人工判定：配合 --review-ident")
    ap.add_argument("--review-reason", default="", help="误判原因（>=3 篇同类原因生成候选规则）")
    ap.add_argument("--review-title", default="", help="文献标题（可选，便于人工回看）")
    ap.add_argument("--review-summary", action="store_true",
                    help="只读查看人工复核账本统计与候选规则")
    args = ap.parse_args()

    # 人工复核账本：纯本地轻量读写，不跑检索/评估，无需拿进程锁
    review_ledger = (STATE_DIR / "eval_review.jsonl").resolve()
    if args.review_summary:
        print(json.dumps(dw_review.summarize(review_ledger), ensure_ascii=False, indent=2))
        sys.exit(0)
    if args.review_ident or args.review_decision or args.review_reason:
        try:
            res = dw_review.record_review(review_ledger, args.review_ident or "",
                                          args.review_decision or "", args.review_reason,
                                          args.review_title)
        except ValueError as e:
            print(f"✗ {e}", file=sys.stderr)
            sys.exit(1)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        sys.exit(0)

    # 进程互斥：并行实例会交错写日志、覆盖 state、重复入库。拿不到锁静默让路
    # （退出码 0，调度器不告警），日志留一句供人工排查。
    lock_fh = _acquire_lock()
    if lock_fh is None:
        log("=" * 50)
        log("已有实例运行（锁被占用），本次退出。")
        sys.exit(0)

    log("=" * 50)
    log(f"WorkBuddy 定时任务 daily_watch 启动（dry_run={args.dry_run}, "
        f"flush_pending={args.flush_pending}）")
    _reset_mcp_breaker()   # 每轮复位：上一轮的 MCP 故障不该拖累这一轮
    _t0 = time.monotonic()
    prune_old_logs()

    # 失败队列补入模式：MCP 恢复后分钟级补账，不必等下一轮完整评估
    if args.flush_pending:
        pending = _pending_load()
        log(f"  ▸ 失败队列补入模式：当前 {len(pending)} 篇")
        if not pending:
            log("  队列为空，无需补入")
            sys.exit(0)
        _warm_zotero_if_down()
        zr = _zotero_add(pending, note_only_top=0)
        left = _pending_load()
        log(f"  补入完成：ok={zr['ok']} failed={zr['failed']} skipped={zr['skipped']} "
            f"topics={zr['topics']} outage={zr.get('outage')} 队列剩余 {len(left)} 篇")
        sys.exit(2 if (zr.get("failed", 0) > 0 or zr.get("outage")) else 0)

    state: dict = {
        "task": "daily_watch",
        "run_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "health": health_check(),
    }

    if not args.dry_run:
        # 检索前预热 Zotero：让 MCP 插件冷启动与 10+ 分钟的检索/评估重叠
        _warm_zotero_if_down()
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
                searched["openalex"] = {
                    "status": oa["status"], "candidates": oa["candidates"],
                    "failed_keywords": oa_failed, "http": oa.get("http", {}),
                }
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
                    # 间歇性失败率约 50%（Playwright 拦截不到响应），失败重试一次
                    pub = run_pubscholar()
                    if pub["status"] == "error":
                        log("    ↻ PubScholar 失败，15s 后重试一次")
                        time.sleep(15)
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
            n_kw = max(1, len(keywords))
            oa_fail = len(searched.get("failed_keywords") or [])
            _search_note = None
            if oa_fail >= 3 or oa_fail >= 0.3 * n_kw:
                _search_note = (
                    f"> ⚠️ **检索部分失败**：{n_kw} 个雷达关键词中有 {oa_fail} 个未取回候选"
                    "（多为 OpenAlex 429 限流），本轮候选池与 Top 可能不完整；"
                    "详见状态文件 search.failed_keywords，可稍后补跑。")
            state["eval"] = _eval_and_report(
                candidates, top_limit=TOP_LIMIT,
                focus_chlorella=args.focus_chlorella,
                prefer_english=args.prefer_english,
                note=_search_note)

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
    # 失败明细进 summary：看板一眼看到哪个环节挂了，不用翻日志（DESIGN.md FR-6）
    pub = state.get("search", {}).get("pubscholar") or {}
    if pub.get("status") not in (None, "ok"):
        state["summary"] += f", pubscholar={pub['status']}"
    zr = e.get("zotero", {}) if isinstance(e, dict) else {}
    z_failed = zr.get("failed", 0)
    if z_failed:
        state["summary"] += f", zotero=failed:{z_failed}"
    if zr.get("outage"):
        state["summary"] += f", zotero=outage:queued{zr.get('queued', 0)}"
    if "imported" in zr:
        state["summary"] += f", zotero=new:{zr['imported']},exists:{zr.get('exists', 0)}"
    if failed_kws:
        # 检索有批次挂掉时，把补跑命令直接写进汇总与日报——否则失败关键词
        # 只存在 state.json 里，人看汇总行根本不知道今天少了哪些课题。
        rerun = "lit search " + " ".join(failed_kws[:6])
        state["summary"] += (f", search=partial:{len(failed_kws)}"
                             f"｜补跑: {rerun}{'…' if len(failed_kws) > 6 else ''}")
        log(f"  ⚠ 检索失败关键词 {len(failed_kws)} 个：{' '.join(failed_kws[:8])}"
            f"{'…' if len(failed_kws) > 8 else ''}")
        # 评估结果若为空，日报补一句补跑提示
        if not e.get("top"):
            _append_rerun_hint(failed_kws)
    # --dry-run 是冒烟体检，不得覆盖最近一次真实运行结果的状态文件
    if not args.dry_run:
        _append_metrics(state, time.monotonic() - _t0)
        save_state(state)
    log(f"汇总：{state['summary']}")
    log("done")
    # 退出码：健康异常/检索报错=1；Zotero 入库失败或整体不可用=2
    # （含 outage：12-24 那种 ok=0/failed=0/skipped=13 不再被结果码 0 掩盖）
    if zr.get("failed", 0) > 0 or zr.get("outage"):
        rc = 2
    elif h != "error" and s not in ("error",):
        rc = 0
    else:
        rc = 1
    if rc == 2:
        log(f"⚠ 退出码 2：Zotero 入库失败 {zr.get('failed', 0)} 篇"
            + (f" / MCP 不可用，{zr.get('queued', 0)} 篇已入队列" if zr.get("outage") else "")
            + "（已入失败队列，可用 --flush-pending 补入）")
    sys.exit(rc)


if __name__ == "__main__":
    main()
