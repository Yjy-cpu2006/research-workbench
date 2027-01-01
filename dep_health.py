# -*- coding: utf-8 -*-
"""P2-3 外部依赖健康检查（只预警、不阻断）。

在定时任务开头跑一次，轻量探测链路依赖：
  1. Zotero MCP（本机 mcp_call.py get_libraries，只读）
  2. Playwright（能否 import + chromium 内核是否安装）
  3. 5 个网络 API（OpenAlex / Europe PMC / arXiv / DeepXiv / PubScholar）轻量可达性

结果写 tasks_state/dep_health.json 与日志，历史对比：若某项从 ok 变 down，
打印「⚠ 状态变化」提醒。任何异常都吞掉，退出码恒 0——健康检查本身
绝不能阻断采集任务。

用法：
  python dep_health.py
  python dep_health.py --quick   # 跳过网络 API（只查本机依赖，秒级）
"""
from __future__ import annotations
import argparse
import datetime as dt
import json
import os
import ssl
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import workbench_paths as wp
import harvest_http as hh

BASE = wp.WORKBENCH
STATE_DIR = wp.STATE_DIR
STATE = wp.STATE_DEP_HEALTH
STATE_QUICK = STATE_DIR / "dep_health_quick.json"
LOG_DIR = wp.LOG_DIR
MCP_CALL = wp.zotero_mcp_script()
# config.json meta.bases.python314 是安装目录（非 exe 路径）；
# 旧版直接拿它当可执行文件 → Windows WinError 5 → Zotero-MCP 永远误报 down。
_py = wp._p("python314",
            str(Path.home() / "AppData" / "Local" / "Programs" / "Python" / "Python314"))
PY = _py / "python.exe" if _py.suffix.lower() != ".exe" else _py

_SSL = ssl.create_default_context()   # 保持证书校验开启
UA = "Mozilla/5.0 WorkBuddy-DepHealth/1.0"

API_PROBES = {
    "OpenAlex": "https://api.openalex.org/works?per-page=1&search=Chlorella",
    "EuropePMC": "https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=Chlorella&format=json&pageSize=1",
    "arXiv": "https://export.arxiv.org/api/query?search_query=all:Chlorella&max_results=1",
    "DeepXiv": "https://data.rag.ac.cn/api/docs",
    "PubScholar": "https://pubscholar.cn/explore",
}
# 与 harvest 共享冷却状态：域名已在熔断冷却中就不重复探测（避免加剧限流）
COOLDOWN_FILE = STATE_DIR / "domain_cooldown.json"


def log(msg: str):
    if sys.stdout:
        print(msg, flush=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lf = LOG_DIR / f"dep_health_{dt.datetime.now():%Y%m%d}.log"
    with lf.open("a", encoding="utf-8") as f:
        f.write(f"[{dt.datetime.now():%H:%M:%S}] {msg}\n")


def _zotero_running() -> bool:
    """Zotero 主进程是否在运行（2027-01-01：区分「未启动」与「真异常」）。

    Windows 用 tasklist，非 Windows 用 pgrep；探测失败按「在运行」处理，
    避免探测本身引入新的误报。
    """
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq zotero.exe"],
                capture_output=True, text=True, timeout=10,
            ).stdout or ""
            return "zotero.exe" in out.lower()
        out = subprocess.run(["pgrep", "-if", "zotero"],
                             capture_output=True, text=True, timeout=10)
        return out.returncode == 0
    except Exception as e:
        log(f"  ℹ Zotero 进程探测失败（按在运行处理）: {type(e).__name__}")
        return True


# 「down」的原因明细（2027-01-01）：供工作台待办区分「未启动」与「真异常」
MCP_DETAIL: dict[str, str] = {}


def probe_mcp() -> str:
    MCP_DETAIL.clear()
    if not MCP_CALL.exists() or not PY.is_file():
        MCP_DETAIL["Zotero-MCP"] = "桥脚本或解释器缺失"
        log(f"  ℹ MCP 探测跳过：桥脚本或解释器缺失（{PY}）")
        return "down"
    if not _zotero_running():
        MCP_DETAIL["Zotero-MCP"] = "Zotero 未启动（进程未运行，非故障）"
        log("  ℹ Zotero 未启动：跳过 MCP 探测（非故障）")
        return "down"
    try:
        proc = subprocess.run(
            [str(PY), str(MCP_CALL), "get_libraries", "{}"],
            capture_output=True, text=True, timeout=60, encoding="utf-8",
        )
        # 优先按 JSON-RPC 结构判定：正常返回里含 "error" 字样（论文标题等）
        # 不该被关键字匹配误判为 down。
        if proc.returncode == 0:
            try:
                payload = json.loads(proc.stdout)
                if isinstance(payload, dict) and ("result" in payload or "jsonrpc" in payload):
                    return "ok"
            except ValueError:
                pass
        out = (proc.stdout or "") + (proc.stderr or "")
        if proc.returncode == 0 and not any(k in out for k in ("Traceback", "Error", "error")):
            return "ok"
        MCP_DETAIL["Zotero-MCP"] = "MCP 调用失败（exit %d）" % proc.returncode
        return "down"
    except Exception as e:
        MCP_DETAIL["Zotero-MCP"] = "探测异常: %s" % type(e).__name__
        log(f"  ℹ MCP 探测异常: {type(e).__name__}: {str(e)[:100]}")
        return "down"


def probe_playwright() -> str:
    try:
        import playwright.sync_api  # noqa: F401
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            # 只检查浏览器可执行文件路径存在，不真正 launch（省时）
            path = pw.chromium.executable_path
            return "ok" if Path(path).exists() else "down"
    except Exception:
        return "down"


def probe_api(url: str, policy: hh.HostPolicy | None = None) -> str:
    host = hh.host_of(url)
    if policy and policy.is_open(host):
        return "cooldown"
    if "api.openalex.org" in host:
        url += "&mailto=" + urllib.parse.quote(hh._contact_email())
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=12, context=_SSL) as r:
            return "ok" if r.status < 400 else "unknown"
    except urllib.error.HTTPError as e:
        # 429 是限流（服务可达），不是数据源故障；标 rate_limited 以免误报 unknown/down
        if e.code == 429:
            return "rate_limited"
        return "unknown" if e.code in (401, 403, 405) else "down"
    except Exception:
        return "down"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="跳过网络 API（只查本机依赖）")
    args = ap.parse_args()

    # P3-5：quick 与全量分开落盘，避免 19:00 的 2 项体检覆盖 19:40 的 7 项状态
    out_state = STATE_QUICK if args.quick else STATE
    log("=" * 50)
    log(f"依赖健康检查（{'quick 本机' if args.quick else '全量 7 项'}，只预警，不阻断）")

    prev = {}
    if out_state.exists():
        try:
            prev = json.loads(out_state.read_text(encoding="utf-8")).get("status", {})
        except Exception:
            pass

    status = {}
    status["Zotero-MCP"] = probe_mcp()
    log(f"  Zotero MCP     : {status['Zotero-MCP']}")
    status["Playwright"] = probe_playwright()
    log(f"  Playwright     : {status['Playwright']}")

    if not args.quick:
        policy = hh.HostPolicy(COOLDOWN_FILE)
        for name, url in API_PROBES.items():
            status[name] = probe_api(url, policy)
            log(f"  {name:14}: {status[name]}")

    # 状态变化预警（上次 ok → 本次 down）
    changes = [k for k, v in status.items() if v == "down" and prev.get(k) == "ok"]
    if changes:
        log(f"  ⚠ 状态恶化：{', '.join(changes)}（上次可用，本次不可用）")
    down = [k for k, v in status.items() if v == "down"]
    if down:
        log(f"  ⚠ 当前不可用：{', '.join(down)}——相关数据源会自动降级，不影响其它源")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    out_state.write_text(json.dumps({
        "checked_at": dt.datetime.now().isoformat(timespec="seconds"),
        "status": status, "degraded": changes, "down": down,
        "detail": dict(MCP_DETAIL),
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"健康检查完成：{len(status)} 项，不可用 {len(down)} 项，结果写入 {out_state}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"依赖健康检查异常（不阻断）: {type(e).__name__}: {str(e)[:120]}")
    sys.exit(0)
