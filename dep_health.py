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
import ssl
import subprocess
import sys
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import workbench_paths as wp

BASE = wp.WORKBENCH
STATE_DIR = wp.STATE_DIR
STATE = wp.STATE_DEP_HEALTH
LOG_DIR = wp.LOG_DIR
MCP_CALL = wp.zotero_mcp_script()
PY = wp._p("python314", r"C:/Users/huawei/AppData/Local/Programs/Python/Python314/python.exe")

_SSL = ssl.create_default_context()
_SSL.check_hostname = False
_SSL.verify_mode = ssl.CERT_NONE
UA = "Mozilla/5.0 WorkBuddy-DepHealth/1.0"

API_PROBES = {
    "OpenAlex": "https://api.openalex.org/works?per-page=1&search=Chlorella",
    "EuropePMC": "https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=Chlorella&format=json&pageSize=1",
    "arXiv": "https://export.arxiv.org/api/query?search_query=all:Chlorella&max_results=1",
    "DeepXiv": "https://data.rag.ac.cn/api/docs",
    "PubScholar": "https://pubscholar.cn/explore",
}


def log(msg: str):
    if sys.stdout:
        print(msg, flush=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    lf = LOG_DIR / f"dep_health_{dt.datetime.now():%Y%m%d}.log"
    with lf.open("a", encoding="utf-8") as f:
        f.write(f"[{dt.datetime.now():%H:%M:%S}] {msg}\n")


def probe_mcp() -> str:
    if not MCP_CALL.exists():
        return "down"
    try:
        proc = subprocess.run(
            [str(PY), str(MCP_CALL), "get_libraries", "{}"],
            capture_output=True, text=True, timeout=60, encoding="utf-8",
        )
        out = (proc.stdout or "") + (proc.stderr or "")
        # 有库列表或 JSON 输出即视为可用；报错关键字则 down
        if proc.returncode == 0 and not any(k in out for k in ("Traceback", "Error", "error")):
            return "ok"
        return "down"
    except Exception:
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


def probe_api(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=12, context=_SSL) as r:
            return "ok" if r.status < 400 else "unknown"
    except urllib.error.HTTPError as e:
        return "unknown" if e.code in (401, 403, 429, 405) else "down"
    except Exception:
        return "down"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quick", action="store_true", help="跳过网络 API（只查本机依赖）")
    args = ap.parse_args()

    log("=" * 50)
    log("依赖健康检查（只预警，不阻断）")

    prev = {}
    if STATE.exists():
        try:
            prev = json.loads(STATE.read_text(encoding="utf-8")).get("status", {})
        except Exception:
            pass

    status = {}
    status["Zotero-MCP"] = probe_mcp()
    log(f"  Zotero MCP     : {status['Zotero-MCP']}")
    status["Playwright"] = probe_playwright()
    log(f"  Playwright     : {status['Playwright']}")

    if not args.quick:
        for name, url in API_PROBES.items():
            status[name] = probe_api(url)
            log(f"  {name:14}: {status[name]}")

    # 状态变化预警（上次 ok → 本次 down）
    changes = [k for k, v in status.items() if v == "down" and prev.get(k) == "ok"]
    if changes:
        log(f"  ⚠ 状态恶化：{', '.join(changes)}（上次可用，本次不可用）")
    down = [k for k, v in status.items() if v == "down"]
    if down:
        log(f"  ⚠ 当前不可用：{', '.join(down)}——相关数据源会自动降级，不影响其它源")

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({
        "checked_at": dt.datetime.now().isoformat(timespec="seconds"),
        "status": status, "degraded": changes, "down": down,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"健康检查完成：{len(status)} 项，不可用 {len(down)} 项，结果写入 {STATE}")


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        log(f"依赖健康检查异常（不阻断）: {type(e).__name__}: {str(e)[:120]}")
    sys.exit(0)
