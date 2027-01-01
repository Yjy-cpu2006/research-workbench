# -*- coding: utf-8 -*-
"""
科研工作台 · 本地启动器与自检器

设计边界：
- 只监听 127.0.0.1，数据不出本机；
- 只能启动 config.json 中登记过的路径，不接受任意路径参数；
- 不修改任何既有软件配置、数据目录或系统设置。

用法：
    python workbench.py            启动服务并打开浏览器
    python workbench.py --check    只做只读体检，不启动服务
    python workbench.py --no-browser
"""
import datetime
import http.server
import json
import os
import re
import shutil
import socket
import socketserver
import sqlite3
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import webbrowser
import time

import paths
import workbench_paths as _wp
import workflow

BASE = os.path.dirname(os.path.abspath(__file__))
_RELAUNCH = {}
CONFIG_PATH = os.path.join(BASE, "config.json")
INDEX_PATH = os.path.join(BASE, "index.html")
# 2027-01-01 v3：前端拆成 index.html 壳 + web/ 静态资源（app.css / app.js），
# 由本地服务按白名单扩展名提供；file:// 静态预览仍可通过相对路径加载
WEB_DIR = os.path.join(BASE, "web")
_STATIC_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
}
_STATIC_CACHE = {}  # name -> (mtime, size, bytes)，按 mtime+size 失效

_LOOPBACK_NAMES = ("127.0.0.1", "localhost", "::1")


def _host_header_ok(value, port):
    """Host 头必须是环回地址 + 本服务端口（可写 localhost / 127.0.0.1 / [::1]）。"""
    value = (value or "").strip().lower()
    if not value or "@" in value:
        return False
    try:
        p = urllib.parse.urlparse("http://" + value)
        host = (p.hostname or "").lower()
        pport = p.port
    except ValueError:
        return False
    if p.path not in ("", "/") or p.username or p.password:
        return False
    if host not in _LOOPBACK_NAMES:
        return False
    if pport is None:
        pport = 80
    return pport == port


def _origin_allowed(origin, port):
    """Origin 必须是本机页面：scheme 为 http(s)，主机为环回，端口等于服务端口。"""
    origin = (origin or "").strip().lower()
    if not origin or origin == "null":
        return False
    try:
        o = urllib.parse.urlparse(origin)
        host = (o.hostname or "").lower()
        pport = o.port
    except ValueError:
        return False
    if o.scheme not in ("http", "https") or host not in _LOOPBACK_NAMES:
        return False
    if pport is None:
        pport = 443 if o.scheme == "https" else 80
    return pport == port


# 2026-12-03 优化：配置按 mtime 缓存（参照 gethomepage 的配置热加载思路），
# 改 config.json 立即生效，同时避免每个请求都重读磁盘
_CFG_CACHE = {"mtime": None, "cfg": None}
# 2026-12-06：index.html 也按 mtime 缓存，避免每次打开页面都重读磁盘
_INDEX_CACHE = {"mtime": None, "body": None}
# 技能索引 1MB+，按 mtime 缓存条数；只读，不参与启动
_SKILLS_CACHE = {"mtime": None, "count": None}
# 端口探测缓存（2027-01-01）：check_port 结果缓存 2 秒，避免每次轮询卡 250ms
_PORT_CACHE = {}
_PORT_CACHE_LOCK = threading.Lock()
_PORT_CACHE_TTL = 2.0

# 2026-12-03 优化：写作进度上云——10 阶段勾选存服务端 state.json（原子写），
# 清浏览器缓存 / 换浏览器不丢失；file:// 静态预览仍由前端 localStorage 兜底
# 2026-12-06：按课题（project）分桶，与 Obsidian 的 project 字段对齐；
# 旧格式 {"stages": {...}} 首次读取时自动迁移到「默认」课题，不丢已有勾选。
STATE_PATH = os.path.join(BASE, "state.json")
# 2027-01-01：改 RLock —— save/import/reset 必须在同一个锁内完成「读-改-写」，
# 旧版只在 os.replace 时加锁，两个并发请求会各自读到旧快照后互相覆盖。
_STATE_LOCK = threading.RLock()
_STAGE_KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")
_PROJECT_RE = re.compile(r"^[^\x00-\x1f\\/:*?\"<>|]{1,40}$")
_MAX_PROJECTS = 24
_DEFAULT_PROJECT = "默认"


def _read_state_raw():
    with _STATE_LOCK:
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}


def _normalize_state(raw):
    """旧格式 → 新格式；坏数据一律回到空状态，不让页面 500。"""
    if not isinstance(raw, dict):
        return {"current": "", "projects": {}}
    if isinstance(raw.get("projects"), dict):
        projects = {}
        for name, proj in raw["projects"].items():
            if not isinstance(proj, dict):
                continue
            stages = proj.get("stages")
            projects[str(name)] = {
                "stages": stages if isinstance(stages, dict) else {},
                "notes": workflow.normalize_notes(proj.get("notes")),
                "saved_at": proj.get("saved_at"),
            }
        current = str(raw.get("current") or "")
        if current not in projects and projects:
            current = sorted(projects)[0]
        return {"current": current, "projects": projects}
    if isinstance(raw.get("stages"), dict):
        return {"current": _DEFAULT_PROJECT,
                "projects": {_DEFAULT_PROJECT: {
                    "stages": raw["stages"], "notes": {},
                    "saved_at": raw.get("saved_at")}}}
    return {"current": "", "projects": {}}


def _clean_project(name):
    name = str(name or "").strip()
    if name in (".", ".."):
        raise ValueError("非法课题名")
    if not _PROJECT_RE.match(name):
        raise ValueError("课题名只允许 1-40 个字符，不能含路径符号或控制字符")
    return name


def load_pipeline_state(project=None):
    """读取某个课题的进度、备注与门禁状态；不传 project 则读当前课题。"""
    state = _normalize_state(_read_state_raw())
    name = _clean_project(project) if project else state["current"]
    proj = state["projects"].get(name) or {"stages": {}, "notes": {}, "saved_at": None}
    stages = dict(proj.get("stages") or {})
    return {
        "project": name,
        "stages": stages,
        "notes": dict(proj.get("notes") or {}),
        "saved_at": proj.get("saved_at"),
        "projects": sorted(state["projects"]),
        # 2027-01-01：阶段定义由 /api/workflow 下发，这里只回计算结果
        "progress": workflow.progress(stages),
        "gates": workflow.gate_status(stages),
    }


def save_pipeline_state(stages, project=None, notes=None, hard_gates=False):
    """校验并原子写入某个课题的进度（可选每阶段备注）。

    整个「读-改-写」都在 _STATE_LOCK 内完成，两个并发请求不会互相覆盖。
    notes=None 表示不改备注（兼容只发 stages 的旧客户端）；传 {} 才是清空备注。
    hard_gates=True（config.meta.hard_gates）时启用硬门禁：
    新勾某道门禁但前置不满足 → ValueError，写入被拒绝。
    返回 {project, saved_at, projects, notes_count}。
    """
    if not isinstance(stages, dict):
        raise ValueError("stages 必须是对象")
    clean = {}
    for k, v in stages.items():
        ks = str(k)
        if not _STAGE_KEY_RE.match(ks):
            raise ValueError("非法阶段键: " + ks)
        if not isinstance(v, bool):
            raise ValueError("阶段值必须是布尔值: " + ks)
        clean[ks] = v
        if len(clean) > 64:
            raise ValueError("阶段数量超过上限 64")
    clean_notes = workflow.clean_notes(notes) if notes is not None else None
    with _STATE_LOCK:
        state = _normalize_state(_read_state_raw())
        name = _clean_project(project or state["current"] or _DEFAULT_PROJECT)
        if name not in state["projects"] and len(state["projects"]) >= _MAX_PROJECTS:
            raise ValueError("课题数量超过上限 %d" % _MAX_PROJECTS)
        saved_at = time.time()
        prev = state["projects"].get(name) or {}
        if hard_gates:
            workflow.enforce_gates(prev.get("stages") or {}, clean)
        final_notes = (clean_notes if clean_notes is not None
                       else dict(prev.get("notes") or {}))
        state["projects"][name] = {"stages": clean, "notes": final_notes,
                                   "saved_at": saved_at}
        state["current"] = name
        payload = json.dumps(state, ensure_ascii=False).encode("utf-8")
        if len(payload) > 65536:
            raise ValueError("状态体积超过上限")
        # 临时文件与 state.json 同目录：os.replace 才能原子替换（跨盘会 WinError 17）
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STATE_PATH) or BASE,
                                   prefix=".state-", suffix=".tmp")
        try:
            os.write(fd, payload)
            os.close(fd)
            fd = -1
            os.replace(tmp, STATE_PATH)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
    return {"project": name, "saved_at": saved_at,
            "projects": sorted(state["projects"]),
            "notes_count": len(final_notes),
            "progress": workflow.progress(clean),
            "gates": workflow.gate_status(clean)}


def load_config():
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        mtime = None
    if _CFG_CACHE["cfg"] is None or _CFG_CACHE["mtime"] != mtime:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        # 2026-12-07 路径脱敏：config.json 只存 ${var} 占位与 meta.bases，
        # 本机绝对路径在加载时展开；公开仓库不泄露目录结构，换机器只改
        # meta.bases 或设同名环境变量
        _CFG_CACHE["cfg"] = paths.resolve_config(raw)
        _CFG_CACHE["mtime"] = mtime
    return _CFG_CACHE["cfg"]


def tool_ok(tool):
    if tool.get("kind") == "url":
        # 2026-12-03：在线服务只校验 scheme，不探测连通（不联网原则不变）
        p = urllib.parse.urlparse(tool.get("path", ""))
        return p.scheme in ("http", "https") and bool(p.hostname)
    path = tool.get("path", "")
    if not os.path.exists(path):
        return False
    interp = tool.get("interpreter")
    return not interp or os.path.isfile(interp)


def _running_ports(cfg):
    """2027-01-01：并行 + 短 TTL 缓存探测 check_port。

    旧版逐个串行探测，一次不通的端口要等满 0.25s 超时（实测 /api/health
    与 /api/ping 各 260ms）。本机 8776 常关，页面每 15 秒刷新都会卡一次。
    现在并发探测、结果缓存 2 秒；启动工具后主动清缓存。
    """
    tools = cfg.get("tools", [])
    wanted = sorted({int(t["check_port"]) for t in tools
                     if t.get("check_port") and tool_ok(t)})
    if not wanted:
        return {}
    now = time.monotonic()
    out, todo = {}, []
    with _PORT_CACHE_LOCK:
        for p in wanted:
            hit = _PORT_CACHE.get(p)
            if hit and now - hit[0] < _PORT_CACHE_TTL:
                out[p] = hit[1]
            else:
                todo.append(p)
    if todo:
        results = {}

        def _one(port):
            try:
                # 环回端口若在监听，握手是毫秒级；0.08s 足够，未监听时不必等满 0.25s
                results[port] = port_in_use(port, timeout=0.08)
            except OSError:
                results[port] = False

        threads = [threading.Thread(target=_one, args=(p,), daemon=True) for p in todo]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        stamp = time.monotonic()
        with _PORT_CACHE_LOCK:
            for p in todo:
                _PORT_CACHE[p] = (stamp, bool(results.get(p)))
        out.update({p: bool(results.get(p)) for p in todo})
    return out


def health(cfg):
    # 2026-12-03 优化（借鉴 gethomepage siteMonitor）：登记了 check_port 的服务
    # 额外探测运行状态，页面直接显示「运行中」
    running = _running_ports(cfg)
    return {
        "ok": True,
        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "host": cfg["meta"].get("host", "127.0.0.1"),
        "port": cfg["meta"].get("port", 8777),
        "tools": [
            {
                "id": t["id"],
                "name": t["name"],
                "stage": t["stage"],
                "kind": t["kind"],
                "desc": t.get("desc", ""),
                "path": t.get("path", ""),
                "ok": tool_ok(t),
                "running": bool(running.get(int(t["check_port"]), False))
                if t.get("check_port") and tool_ok(t) else False,
            }
            for t in cfg["tools"]
        ],
    }


def health_brief(cfg):
    """给页面的精简版健康信息（2027-01-01）：只回 id/ok/running 与汇总。

    完整版 health() 带 name/desc/path（约 13 KB），页面已从 /api/tools 拿到
    这些静态字段；每 15 秒轮询只需要状态位。
    """
    running = _running_ports(cfg)
    tools = []
    for t in cfg["tools"]:
        ok = tool_ok(t)
        cp = t.get("check_port")
        tools.append({
            "id": t["id"],
            "ok": ok,
            "running": bool(ok and cp and running.get(int(cp), False)),
        })
    return {
        "ok": True,
        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "ok_count": sum(1 for r in tools if r["ok"]),
        "total": len(tools),
        "tools": tools,
    }


def port_in_use(port, timeout=0.25):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    finally:
        s.close()


# ── 2026-12-06 今日概况：只读聚合已有资产（雷达 / 记忆库 / 技能索引 / 磁盘）──
# 数据源全部写在 config.json 的 meta.ops 里；缺哪项就少显示哪项，不报错、不联网。
_DIGEST_HEAD_RE = re.compile(r"^#\s*每日文献雷达\s*·\s*(\d{4}-\d{2}-\d{2})", re.M)
_DIGEST_RUN_RE = re.compile(r"运行\s*([0-9:]{3,8})\s*｜\s*新增\s*(\d+)\s*篇")
_DIGEST_PAPER_RE = re.compile(
    r"^- \*\*(.+?)\*\* — .*?\[(\w+)\]\((https?://[^)]+)\)\s*$")
_DIGEST_CLAIM_RE = re.compile(r"^\s+- 🅐 最强断言：(.+)$")
_DIGEST_NUMS_RE = re.compile(r"^\s+- 🅑 量化证据：(.+)$")


def _read_json_quiet(path, limit=16 * 1024 * 1024):
    """读 JSON；不存在/损坏/过大一律返回 None，不让仪表盘拖垮服务。"""
    try:
        if not os.path.isfile(path) or os.path.getsize(path) > limit:
            return None
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _digest_latest(path):
    """解析最近一次「每日文献雷达 · 日期」与 triage 抽出的建议精读项。

    只读文本、不调用模型：triage 的断言/数字行本来就是程序校验过的原文子串。
    """
    try:
        size = os.path.getsize(path)
        if size > 2 * 1024 * 1024:
            return None
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return _parse_digest_text(f.read())
    except OSError:
        return None


def _parse_digest_text(text):
    """纯文本解析（单独抽出便于自检，不碰文件系统）。"""
    heads = list(_DIGEST_HEAD_RE.finditer(text))
    if not heads:
        return {"date": None}
    last = heads[-1]
    batch = text[last.start():]
    run = _DIGEST_RUN_RE.search(batch[:400])
    picks, cur = [], None
    for line in batch.splitlines():
        m = _DIGEST_PAPER_RE.match(line)
        if m:
            cur = {"title": m.group(1).strip(), "channel": m.group(2),
                   "url": m.group(3)}
            continue
        if cur is None:
            continue
        m = _DIGEST_CLAIM_RE.match(line)
        if m:
            cur["claim"] = m.group(1).strip()
            continue
        m = _DIGEST_NUMS_RE.match(line)
        if m:
            cur["numbers"] = m.group(1).strip()
            if cur.get("claim"):
                picks.append(cur)
            cur = None
    return {
        "date": last.group(1),
        "run_at": run.group(1) if run else None,
        "new_count": int(run.group(2)) if run else None,
        "picks": picks[:8],
    }


def _memory_stats(path):
    """只读连接记忆库统计条数；WAL 库读不到就退 immutable，再不行返回 None。"""
    for uri in ("file:%s?mode=ro" % path.replace("\\", "/"),
                "file:%s?mode=ro&immutable=1" % path.replace("\\", "/")):
        con = None
        try:
            con = sqlite3.connect(uri, uri=True, timeout=0.5)
            records = con.execute("SELECT count(*) FROM records").fetchone()[0]
            try:
                chunks = con.execute("SELECT count(*) FROM chunks").fetchone()[0]
            except sqlite3.Error:
                chunks = None
            return {"records": records, "chunks": chunks,
                    "mtime": os.path.getmtime(path)}
        except (sqlite3.Error, OSError):
            continue
        finally:
            if con is not None:
                try:
                    con.close()
                except sqlite3.Error:
                    pass
    return None


def _skills_stats(path):
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return None
    if _SKILLS_CACHE["mtime"] != mtime:
        data = _read_json_quiet(path)
        count = None
        if isinstance(data, dict):
            if isinstance(data.get("skills"), list):
                count = len(data["skills"])
            elif isinstance(data.get("count"), int):
                count = data["count"]
        elif isinstance(data, list):
            count = len(data)
        _SKILLS_CACHE.update(mtime=mtime, count=count)
    return {"count": _SKILLS_CACHE["count"], "mtime": mtime}


def dashboard(cfg):
    """把「已经在跑的东西」摊到页面上：今日新文献、记忆库规模、技能索引、磁盘余量。"""
    ops = cfg.get("meta", {}).get("ops") or {}
    out = {"generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")}

    radar_dir = ops.get("radar_dir")
    if radar_dir:
        state = _read_json_quiet(os.path.join(radar_dir, "state.json")) or {}
        keys = state.get("keys")
        keys = keys if isinstance(keys, dict) else {}
        today = datetime.date.today().isoformat()
        digest_path = os.path.join(radar_dir, "digest", "digest.md")
        try:
            dstat = os.stat(digest_path)
            dsize, dmtime = dstat.st_size, dstat.st_mtime
        except OSError:
            dsize = dmtime = None
        out["radar"] = {
            "updated_at": state.get("updated_at"),
            "today_new": sum(1 for v in keys.values() if v == today),
            "seen_total": len(keys),
            "digest": _digest_latest(digest_path),
            "digest_size": dsize,
            "digest_mtime": dmtime,
            "digest_path": digest_path,
        }

    db = ops.get("memory_db")
    if db:
        stats = _memory_stats(db)
        if stats:
            out["memory"] = stats

    idx = ops.get("skills_index")
    if idx:
        stats = _skills_stats(idx)
        if stats:
            out["skills"] = stats

    # 2026-12-06：WorkBuddy 定时任务（Windows 任务计划程序每日 12:00 唤起
    # daily_watch.py）的最近一次状态，只读展示在看板上
    watch_state = os.path.join(BASE, "tasks_state", "daily_watch_state.json")
    if os.path.isfile(watch_state):
        st = _read_json_quiet(watch_state) or {}
        if st:
            out["daily_watch"] = st

    try:
        usage = shutil.disk_usage(ops.get("disk") or "D:\\")
        out["disk"] = {"total": usage.total, "free": usage.free, "used": usage.used}
    except OSError:
        pass
    return out


# 2026-12-25：运行指挥台（一期）。把后台管道的状态与账本接到桌面页面。
# 分层单向：数据层(_read_json_quiet/_ops_quarantine_cards) → 计算层(_ops_today_items/ops_snapshot)
# → 路由层(do_GET/do_POST)。渲染在前端，各层之间无双向调用。
_OPS_AUDIT_LOCK = threading.Lock()
_OPS_ACTION_LOCK = threading.Lock()
_OPS_AUDIT = os.path.join(BASE, "tasks_state", "workbench_ops.jsonl")
_OPS_AUDIT_MAX = 1024 * 1024  # 1 MB 后滚动保留一份上一代，避免无界增长
_MAX_BODY = 2 * 1024 * 1024   # POST 请求体上限 2 MB（导入恢复足够，防超大包占内存）


def _ops_audit(action, detail):
    """只追加审计记录，不覆盖历史；超过 1 MB 时滚动保留上一代。"""
    try:
        rec = {"at": datetime.datetime.now().isoformat(timespec="seconds"),
               "action": action, "detail": detail}
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with _OPS_AUDIT_LOCK:
            try:
                if os.path.getsize(_OPS_AUDIT) > _OPS_AUDIT_MAX:
                    rotated = _OPS_AUDIT + ".1"
                    os.replace(_OPS_AUDIT, rotated)  # 覆盖上一代，始终只保留 1 份历史
            except OSError:
                pass
            with open(_OPS_AUDIT, "a", encoding="utf-8") as f:
                f.write(line)
    except OSError:
        pass


def _ops_quarantine_cards(limit=30):
    """数据层：读隔离待核卡片（含按日期分子目录），只取最近 limit 张。"""
    root = _wp.DEST_ROOT / _wp.QUARANTINE_DIR
    if not root.is_dir():
        return []
    try:
        files = [p for p in root.rglob("*.md") if p.is_file()]
    except OSError:
        return []
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    cards = []
    for p in files[:limit]:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")[:1500]
            mtime = datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M")
        except OSError:
            continue
        title = text[2:].split("\n", 1)[0].strip() if text.startswith("# ") else p.stem
        m_reason = re.search(r"隔离（[^）]*）[：:]\s*(.+)", text)
        m_run = re.search(r"run_id[：:]\s*(\S+)", text)
        m_sugg = re.search(r"人工确认后可移回\s*(\S+?)\s*目录", text)
        cards.append({
            "id": p.relative_to(root).as_posix(),
            "title": title[:140],
            "kind": "边界待核" if "边界待核" in text[:400] else "明确跑题",
            "reason": (m_reason.group(1).strip() if m_reason else "")[:200],
            "run_id": m_run.group(1) if m_run else "",
            "suggested_dir": m_sugg.group(1) if m_sugg else "",
            "mtime": mtime,
        })
    return cards


def _ops_inventory_summary():
    """数据层：只读解析「全任务成果清单」顶部 KPI，避免每次请求重扫文献库。"""
    path = _wp.DEST_ROOT / "全任务成果清单.html"
    if not path.is_file():
        return {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")[:300000]
        kpis = re.findall(
            r'<div class="kpi">\s*<div class="n">\s*(\d+)\s*</div>\s*<div class="l">\s*([^<]+?)\s*</div>\s*</div>', text)
        def pick(word):
            for n, label in kpis:
                if word in label:
                    return int(n)
            return 0
        same = re.search(r"本次检出\s*(\d+)\s*组", text)
        return {
            "path": str(path),
            "mtime": datetime.datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
            "total": pick("文献总数"),
            "pdf": pick("带 PDF"),
            "meta_only": pick("仅元数据"),
            "directions": pick("覆盖主题"),
            "same_title_multi_doi": int(same.group(1)) if same else 0,
        }
    except OSError:
        return {}


def _ops_backup_state():
    """写 state.json 前先留一份带时间戳的备份（同目录，_lock 内执行）。"""
    if not os.path.isfile(STATE_PATH):
        return None
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    dst = os.path.join(_wp.STATE_DIR, "state_backup_%s.json" % stamp)
    with _STATE_LOCK:
        shutil.copy2(STATE_PATH, dst)
    return os.path.basename(dst)


def _ops_write_state(state):
    """原子写 state.json（与 save_pipeline_state 同目录 replace，防跨盘）。"""
    payload = json.dumps(state, ensure_ascii=False).encode("utf-8")
    if len(payload) > 65536:
        raise ValueError("状态体积超过上限")
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(STATE_PATH) or BASE,
                               prefix=".state-", suffix=".tmp")
    try:
        os.write(fd, payload)
        os.close(fd)
        fd = -1
        with _STATE_LOCK:
            os.replace(tmp, STATE_PATH)
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def _ops_recent_files(pattern, limit=5):
    """数据层：列出 tasks_state 下匹配前缀的最近文件（只读元信息）。"""
    try:
        files = [p for p in _wp.STATE_DIR.glob(pattern) if p.is_file()]
    except OSError:
        return []
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [{"name": p.name,
             "mtime": datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y-%m-%d %H:%M"),
             "size": p.stat().st_size} for p in files[:limit]]


def _ops_lock_probe(lock_path):
    """只读探测 OS 级文件锁是否仍被进程持有；不截断、不改写锁文件。

    daily_watch.lock 是进程互斥用的 OS 级锁：进程退出自动释放，但文件本身保留。
    因此不能用文件存在或 mtime 判「滞留」——那会把正常结束的旧锁误报为异常。
    """
    info = {"present": False, "held": False, "age_hours": None, "since": ""}
    if not lock_path.is_file():
        return info
    try:
        st = lock_path.stat()
        info["present"] = True
        info["age_hours"] = round((time.time() - st.st_mtime) / 3600.0, 1)
        info["since"] = datetime.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M")
        # r+b 不截断原文件；只用非阻塞探测，立即释放，不干扰正在运行的任务
        with open(lock_path, "r+b") as fh:
            try:
                import msvcrt
                try:
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                    info["held"] = False
                except OSError:
                    info["held"] = True
            except ImportError:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_NB | fcntl.LOCK_EX)
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                    info["held"] = False
                except OSError:
                    info["held"] = True
    except OSError:
        pass
    return info


def _ops_data_layer():
    """只读聚合 P1 数据层：SQLite 计数、过滤链、逐源命中、复核账本与运行锁。"""
    state = _wp.STATE_DIR
    out = {
        "sqlite": {"available": False, "tables": {}, "size": 0},
        "meta_run": None,
        "filter_stats": {},
        "source_stat": {},
        "outcome": {},
        "review": {"total": 0, "applied": 0, "dedup": 0},
        "lock": {"present": False, "held": False, "age_hours": None, "since": ""},
        "error": "",
    }
    db = state / "harvest.sqlite3"
    if db.is_file():
        try:
            # 只读 URI 模式：绝不因页面查看而给生产库加写锁或建 -wal 文件
            uri = "file:%s?mode=ro" % urllib.parse.quote(str(db).replace("\\", "/"), safe="/:")
            conn = sqlite3.connect(uri, uri=True, timeout=2)
            try:
                for t in ("runs", "papers", "downloads", "oa_hits", "quarantine", "source_calls"):
                    try:
                        out["sqlite"]["tables"][t] = conn.execute(
                            'SELECT COUNT(*) FROM "%s"' % t).fetchone()[0]
                    except sqlite3.Error:
                        out["sqlite"]["tables"][t] = None
                try:
                    row = conn.execute(
                        "SELECT run_id, base_date, started_at, finished_at, duration_s "
                        "FROM runs ORDER BY started_at DESC LIMIT 1").fetchone()
                    if row:
                        # 旧版库列数可能更少，按实际行长度截断
                        out["meta_run"] = dict(zip(
                            ("run_id", "base_date", "started_at", "finished_at", "duration_s"), row,
                            strict=False))
                except sqlite3.Error:
                    pass  # 旧版库缺列时降级，后续由 search_meta.json 补齐
            finally:
                conn.close()
            if all(v is None for v in out["sqlite"]["tables"].values()):
                out["error"] = "SQLite 结构损坏或版本不兼容"
            else:
                out["sqlite"]["available"] = True
                out["sqlite"]["size"] = db.stat().st_size
        except (sqlite3.Error, OSError) as exc:
            out["error"] = "SQLite 读取失败：%s" % str(exc)[:120]
    else:
        out["error"] = "P1 数据层尚未生成 harvest.sqlite3"

    meta = _read_json_quiet(str(state / "search_meta.json")) or {}
    runs = meta.get("runs") if isinstance(meta, dict) else []
    if isinstance(runs, list) and runs and isinstance(runs[-1], dict):
        r = runs[-1]
        out["meta_run"] = {k: r.get(k) for k in
                           ("run_id", "base_date", "duration_s", "window", "dry_run",
                            "regression_warnings")}
        out["filter_stats"] = r.get("filter_stats") if isinstance(r.get("filter_stats"), dict) else {}
        out["source_stat"] = r.get("source_stat") if isinstance(r.get("source_stat"), dict) else {}
        out["outcome"] = r.get("outcome") if isinstance(r.get("outcome"), dict) else {}

    review_log = state / "quarantine_review.jsonl"
    if review_log.is_file():
        try:
            with open(review_log, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    out["review"]["total"] += 1
                    if rec.get("applied"):
                        out["review"]["applied"] += 1
                    if rec.get("dedup"):
                        out["review"]["dedup"] += 1
        except OSError:
            pass

    out["lock"] = _ops_lock_probe(state / "daily_watch.lock")
    return out


def _ops_today_items(parts):
    """计算层：由已读取的状态生成「今天要处理」；未解决的项自动顺延并标注天数。"""
    today = datetime.date.today().isoformat()
    items = []

    def add(key, severity, title, detail, action, action_label, since=""):
        overdue = False
        overdue_days = 0
        if since and len(since) >= 10 and since[:10] < today:
            try:
                d0 = datetime.date.fromisoformat(since[:10])
                overdue_days = (datetime.date.today() - d0).days
                overdue = overdue_days > 0
            except ValueError:
                pass
        if overdue:
            severity = "danger"
        items.append({
            "id": key, "severity": severity, "title": title,
            "detail": detail + ("｜已顺延 %d 天" % overdue_days if overdue else ""),
            "action": action, "action_label": action_label,
            "overdue": overdue, "since": since[:16],
        })

    pending = parts["pending"]
    n_pending = len(pending.get("items") or [])
    if n_pending:
        add("pending_zotero", "danger", "Zotero 入库失败队列 %d 篇" % n_pending,
            "失败条目已落盘，补入前会自动核对是否已在库", "flush_pending", "一键补入")

    dw = parts["daily_watch"]
    run_at = str(dw.get("run_at") or "")
    health = dw.get("health") or {}
    eval_ = dw.get("eval") or {}
    zotero = eval_.get("zotero") or {}
    warns = []
    if health.get("status") not in ("healthy", None):
        warns.append("依赖健康 %s" % health.get("status"))
    if (dw.get("search") or {}).get("status") == "error":
        warns.append("检索失败")
    if zotero.get("outage"):
        warns.append("Zotero MCP 中断")
    if zotero.get("failed", 0) or zotero.get("queued", 0):
        warns.append("入库失败 %d / 入队 %d" % (zotero.get("failed", 0), zotero.get("queued", 0)))
    if warns:
        add("daily_watch", "warn", "评估入库异常：" + "；".join(warns),
            "run_at %s" % (run_at or "未知"), "open_report", "查看日报", run_at)

    for tag, hd in (("全量体检", parts["health_full"]), ("快速体检", parts["health_quick"])):
        if not hd:
            continue
        detail = hd.get("detail") or {}
        bad = list(dict.fromkeys((hd.get("down") or []) + (hd.get("degraded") or [])))
        # 2027-01-01：Zotero 未启动是环境状态，不是故障——文案区分，避免虚惊
        not_running = [n for n in bad if "未启动" in str(detail.get(n) or "")]
        real_bad = [n for n in bad if n not in not_running]
        for n in not_running:
            add("dep_idle_" + tag + n, "info",
                "%s：%s 未启动（Zotero 不在运行，非故障；启动后自动恢复）" % (tag, n),
                "检查于 %s" % (hd.get("checked_at") or "未知"),
                "goto_telemetry", "查看遥测", str(hd.get("checked_at") or ""))
        if real_bad:
            add("dep_" + tag, "warn", "%s异常：%s" % (tag, "、".join(real_bad)),
                "检查于 %s" % (hd.get("checked_at") or "未知"),
                "goto_telemetry", "查看遥测", str(hd.get("checked_at") or ""))

    hist = parts["metrics"]
    last = hist[-1] if hist else None
    if last and (last.get("regression_warnings") or last.get("alerts")):
        msg = (last.get("regression_warnings") or last.get("alerts"))[0]
        add("regression", "warn", "采集回归预警：%s" % msg,
            "run_id %s" % (last.get("run_id") or "未知"),
            "goto_telemetry", "查看遥测", str(last.get("base_date") or ""))

    eval_hist = parts["eval_metrics"]
    eval_last = eval_hist[-1] if eval_hist else None
    if eval_last and (eval_last.get("alerts") or eval_last.get("regression_warnings")):
        msg = (eval_last.get("alerts") or eval_last.get("regression_warnings"))[0]
        add("eval_regression", "warn", "评估入库回归预警：%s" % msg,
            "run_id %s" % (eval_last.get("run_id") or "未知"),
            "goto_telemetry", "查看遥测", str(eval_last.get("date") or ""))

    proposals = (parts["proposals"] or {}).get("proposals") or {}
    if proposals:
        add("rule_proposals", "warn", "候选规则 %d 条待人工确认" % len(proposals),
            "自动运行不会自行改写词表，需你点头后晋升", "goto_quarantine", "去复核")

    cards = parts["cards"]
    if cards:
        add("quarantine", "info", "隔离待核最近 %d 张卡片" % len(cards),
            "最新 %s" % cards[0]["mtime"], "goto_quarantine", "去复核", cards[0]["mtime"])

    dl = parts.get("data_layer") or {}
    if dl.get("error"):
        add("data_layer", "danger", "P1 数据层异常：%s" % dl["error"],
            "检查 harvest.sqlite3 与 search_meta.json", "goto_assets", "查看资产", "")
    lk = dl.get("lock") or {}
    if lk.get("held"):
        add("watch_running", "info", "评估入库任务运行中（自 %s）" % (lk.get("since") or "未知"),
            "锁正被进程持有，属正常状态", "goto_telemetry", "查看遥测", "")

    if not items:
        add("all_clear", "ok", "今日运行无异常",
            "失败队列、依赖体检、回归预警与规则提案均为空", "", "")
    return items


_HARVEST_ROW_KEYS = ("run_id", "base_date", "total_duration_s", "pdf_ok", "pdf_fail",
                     "quarantined", "raw", "fresh", "regression_warnings")
_EVAL_ROW_KEYS = ("run_id", "date", "duration_s", "zotero", "eval",
                  "alerts", "regression_warnings")


def _slim_row(row, keys):
    """只保留白名单字段；缺失的键不补，保持原始语义。"""
    return {k: row[k] for k in keys if k in row}


def ops_snapshot(cfg):
    """只读聚合：今日待办 / 管道遥测 / 隔离复核队列，供页面一次拉取。"""
    state = _wp.STATE_DIR
    parts = {
        "pending": _read_json_quiet(str(state / "pending_zotero.json")) or {},
        "daily_watch": _read_json_quiet(str(state / "daily_watch_state.json")) or {},
        "health_full": _read_json_quiet(str(state / "dep_health.json")),
        "health_quick": _read_json_quiet(str(state / "dep_health_quick.json")),
        "proposals": _read_json_quiet(str(state / "rule_proposals.json")),
        "metrics": [],
        "eval_metrics": [],
    }
    m_raw = _read_json_quiet(str(state / "harvest_metrics.json")) or {}
    hist = (m_raw.get("history") or []) if isinstance(m_raw, dict) else (m_raw if isinstance(m_raw, list) else [])
    parts["metrics"] = [h for h in hist if isinstance(h, dict)]
    e_raw = _read_json_quiet(str(state / "daily_watch_metrics.json")) or []
    if isinstance(e_raw, dict):
        e_raw = e_raw.get("history") or []
    parts["eval_metrics"] = [h for h in e_raw if isinstance(h, dict)] if isinstance(e_raw, list) else []
    parts["cards"] = _ops_quarantine_cards(12)
    parts["data_layer"] = _ops_data_layer()

    recent = parts["metrics"][-7:]
    eval_recent = parts["eval_metrics"][-7:]
    def median_of(key, rows=None):
        vals = [h.get(key) for h in (rows if rows is not None else recent)
                if isinstance(h.get(key), (int, float))]
        vals.sort()
        if not vals:
            return None
        mid = len(vals) // 2
        return round(vals[mid] if len(vals) % 2 else (vals[mid - 1] + vals[mid]) / 2, 1)

    review_log = state / "quarantine_review.jsonl"
    review_count = 0
    if review_log.is_file():
        try:
            with open(review_log, "r", encoding="utf-8", errors="replace") as f:
                review_count = sum(1 for line in f if line.strip())
        except OSError:
            pass

    cd = _read_json_quiet(str(state / "domain_cooldown.json")) or {}
    oa = _read_json_quiet(str(state / "oa_hits.json")) or {}
    harvest = _read_json_quiet(str(state / "harvest_state.json")) or {}
    # 2027-01-01：载荷瘦身——只下发页面真正渲染的字段（原样回传 14 次完整记录
    # 约 33 KB，其中 host_policy / 长摘要等页面并不使用）
    harvest_rows = parts["metrics"][-14:]
    eval_rows = parts["eval_metrics"][-14:]
    return {
        "generated_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "today": _ops_today_items(parts),
        "telemetry": {
            "history": [_slim_row(h, _HARVEST_ROW_KEYS) for h in harvest_rows],
            "baseline": {
                "count": len(recent),
                "duration_s": median_of("total_duration_s"),
                "pdf_ok": median_of("pdf_ok"),
                "pdf_fail": median_of("pdf_fail"),
                "quarantined": median_of("quarantined"),
            },
            "health_full": parts["health_full"],
            "health_quick": parts["health_quick"],
            "domain_cooldown": cd.get("hosts") if isinstance(cd, dict) else {},
            "oa_hits_count": len(oa) if isinstance(oa, dict) else 0,
            "harvest_latest": {
                "base_date": harvest.get("base_date"),
                "fresh": harvest.get("fresh"),
                "pdf_ok": harvest.get("pdf_ok"),
                "pdf_fail": harvest.get("pdf_fail"),
                "quarantined": harvest.get("quarantined"),
                "source_stat": harvest.get("source_stat") or {},
            },
            "eval_history": [_slim_row(h, _EVAL_ROW_KEYS) for h in eval_rows],
            "eval_baseline": {
                "count": len(eval_recent),
                "duration_s": median_of("duration_s", eval_recent),
            },
        },
        "quarantine": {
            "cards": parts["cards"],
            "proposals": parts["proposals"].get("proposals") if isinstance(parts["proposals"], dict) else {},
            "review_count": review_count,
        },
        "assets": {
            "inventory": _ops_inventory_summary(),
            "pipeline": load_pipeline_state(),
            "backups": _ops_recent_files("state_backup_*.json", 5),
            "audit": _ops_recent_files("workbench_ops.jsonl", 1),
            "data_layer": parts["data_layer"],
        },
    }


def ops_action(data):
    """受控写操作：仅复核决定与失败队列补入；动作白名单 + 路径白名单 + 审计。"""
    import quality_gate
    action = str(data.get("action") or "")
    if action == "review":
        card_id = str(data.get("card_id") or "")
        decision = str(data.get("decision") or "")
        apply = bool(data.get("apply"))
        if decision not in ("move_back", "keep_quarantined"):
            return {"ok": False, "error": "不支持的复核决定"}
        root = (_wp.DEST_ROOT / _wp.QUARANTINE_DIR).resolve()
        try:
            card = (root / card_id).resolve()
        except OSError:
            return {"ok": False, "error": "卡片路径无效"}
        if root not in card.parents or not card.is_file() or card.suffix.lower() != ".md":
            return {"ok": False, "error": "卡片路径不在隔离待核目录内"}
        rec = quality_gate.review_decision(card, decision, apply=apply)
        _ops_audit("review", {"card_id": card_id, "decision": decision, "apply": apply})
        return {"ok": True, "record": rec}
    if action == "flush_pending":
        pending = _read_json_quiet(str(_wp.STATE_DIR / "pending_zotero.json")) or {}
        if not (pending.get("items") or []):
            return {"ok": True, "message": "失败队列为空，无需补入"}
        with _OPS_ACTION_LOCK:
            try:
                proc = subprocess.run(
                    [sys.executable, os.path.join(BASE, "daily_watch.py"), "--flush-pending"],
                    cwd=BASE, capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=300)
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": "补入超时（300s），请检查 Zotero MCP 状态"}
        tail = "\n".join((proc.stdout or "").splitlines()[-12:])
        _ops_audit("flush_pending", {"rc": proc.returncode})
        return {"ok": proc.returncode == 0, "rc": proc.returncode, "tail": tail}
    if action == "import_state":
        payload = data.get("state")
        if not isinstance(payload, dict) or not isinstance(payload.get("projects"), dict):
            return {"ok": False, "error": "备份格式不含课题进度（projects）"}
        projects = payload["projects"]
        if len(projects) > _MAX_PROJECTS:
            return {"ok": False, "error": "课题数量超过上限 %d" % _MAX_PROJECTS}
        clean = {"current": "", "projects": {}}
        now = time.time()
        try:
            for name, item in projects.items():
                pname = _clean_project(name)
                if pname in clean["projects"]:
                    raise ValueError("课题重名: " + pname)
                stages = (item or {}).get("stages") if isinstance(item, dict) else None
                if not isinstance(stages, dict):
                    raise ValueError("课题 %s 缺少 stages" % pname)
                c_stages = {}
                for k, v in stages.items():
                    ks = str(k)
                    if not _STAGE_KEY_RE.match(ks) or not isinstance(v, bool):
                        raise ValueError("非法阶段项: " + ks)
                    c_stages[ks] = v
                c_notes = workflow.normalize_notes(
                    item.get("notes") if isinstance(item, dict) else None)
                clean["projects"][pname] = {"stages": c_stages, "notes": c_notes,
                                            "saved_at": now}
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        cur = str(payload.get("current") or "").strip()
        clean["current"] = cur if cur in clean["projects"] else (
            sorted(clean["projects"])[0] if clean["projects"] else _DEFAULT_PROJECT)
        with _STATE_LOCK:
            backup = _ops_backup_state()
            _ops_write_state(clean)
        _ops_audit("import_state", {"backup": backup, "projects": sorted(clean["projects"])})
        return {"ok": True, "backup": backup, "projects": sorted(clean["projects"])}
    if action == "reset_stages":
        with _STATE_LOCK:
            state = _normalize_state(_read_state_raw())
            try:
                name = (_clean_project(str(data.get("project") or ""))
                        if data.get("project") else state["current"])
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if name not in state["projects"]:
                return {"ok": False, "error": "课题不存在: " + name}
            backup = _ops_backup_state()
            # 2027-01-01：清空进度同时清空该课题的备注，避免旧证据挂在新进度上
            state["projects"][name] = {"stages": {}, "notes": {}, "saved_at": time.time()}
            _ops_write_state(state)
        _ops_audit("reset_stages", {"project": name, "backup": backup})
        return {"ok": True, "project": name, "backup": backup}
    if action == "rename_project":
        with _STATE_LOCK:
            state = _normalize_state(_read_state_raw())
            try:
                old_name = _clean_project(str(data.get("project") or "") or state["current"])
                new_name = _clean_project(str(data.get("new_name") or ""))
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if old_name not in state["projects"]:
                return {"ok": False, "error": "课题不存在: " + old_name}
            if new_name == old_name:
                return {"ok": False, "error": "新名称与原名称相同"}
            if new_name in state["projects"]:
                return {"ok": False, "error": "课题已存在: " + new_name}
            backup = _ops_backup_state()
            state["projects"][new_name] = state["projects"].pop(old_name)
            if state["current"] == old_name:
                state["current"] = new_name
            _ops_write_state(state)
        _ops_audit("rename_project", {"from": old_name, "to": new_name, "backup": backup})
        return {"ok": True, "project": new_name, "from": old_name,
                "backup": backup, "projects": sorted(state["projects"])}
    if action == "delete_project":
        with _STATE_LOCK:
            state = _normalize_state(_read_state_raw())
            try:
                name = _clean_project(str(data.get("project") or "") or state["current"])
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if name not in state["projects"]:
                return {"ok": False, "error": "课题不存在: " + name}
            if len(state["projects"]) <= 1:
                return {"ok": False, "error": "至少保留一个课题"}
            backup = _ops_backup_state()
            state["projects"].pop(name, None)
            if state["current"] == name:
                state["current"] = sorted(state["projects"])[0]
            _ops_write_state(state)
        _ops_audit("delete_project", {"project": name, "backup": backup})
        return {"ok": True, "project": name, "current": state["current"],
                "projects": sorted(state["projects"]), "backup": backup}
    return {"ok": False, "error": "不支持的操作"}


def launch(tool):
    """只接受 registry 中的白名单条目；3 秒内同一项不重复启动。"""
    tid = tool["id"]
    stamp = time.time()
    # 2026-12-03 优化：顺手清理过期防抖记录，_RELAUNCH 不再无限增长
    for k in [k for k, v in _RELAUNCH.items() if stamp - v > 60]:
        _RELAUNCH.pop(k, None)
    if stamp - _RELAUNCH.get(tid, 0) < 3:
        raise RuntimeError("刚刚启动过，请稍候再点")
    check_port = tool.get("check_port")
    if check_port and port_in_use(check_port):
        return {"ok": True, "id": tid, "name": tool["name"], "already": True,
                "message": "服务已在运行（端口 %s 已占用）" % check_port}
    kind = tool.get("kind")
    path = tool.get("path", "")
    if not tool_ok(tool):
        raise RuntimeError("路径不存在: " + path)
    if kind == "exe":
        subprocess.Popen([path], cwd=os.path.dirname(path) or BASE, shell=False)
    elif kind in ("file", "folder", "url"):
        # 2026-12-03 新增 url 类型：在线文献服务（WisPaper / DeepXiv 等）。
        # scheme 必须显式 http/https 白名单；os.startfile 不经 shell。
        if kind == "url":
            parsed = urllib.parse.urlparse(path)
            if parsed.scheme not in ("http", "https"):
                raise RuntimeError("url 类型只允许 http/https: " + path)
        os.startfile(path)  # Windows 外壳关联，目录会打开资源管理器
    elif kind == "python_script":
        interpreter = tool.get("interpreter") or sys.executable
        args = [interpreter, path] + list(tool.get("args", []))
        subprocess.Popen(args, cwd=tool.get("cwd") or os.path.dirname(path) or BASE, shell=False)
    else:
        raise RuntimeError("未知类型: " + str(kind))
    _RELAUNCH[tid] = stamp
    # 刚启动的服务可能是 check_port 类，清掉端口缓存让下次健康检查立即看到「运行中」
    with _PORT_CACHE_LOCK:
        _PORT_CACHE.clear()
    return {"ok": True, "id": tid, "name": tool["name"]}


def read_index():
    """index.html 按 mtime 缓存（2026-12-06），改完刷新即生效，无需重启。"""
    try:
        mtime = os.path.getmtime(INDEX_PATH)
    except OSError:
        mtime = None
    if _INDEX_CACHE["body"] is None or _INDEX_CACHE["mtime"] != mtime:
        with open(INDEX_PATH, "rb") as f:
            _INDEX_CACHE["body"] = f.read()
        _INDEX_CACHE["mtime"] = mtime
    return _INDEX_CACHE["body"]


class Handler(http.server.BaseHTTPRequestHandler):
    # 不暴露 Python 版本（旧版响应头是 Server: BaseHTTP/0.6 Python/3.13.14）
    server_version = "ResearchWorkbench"
    sys_version = ""

    def log_message(self, fmt, *args):
        print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, obj, content_type="application/json; charset=utf-8", extra=None):
        if isinstance(obj, bytes):
            body = obj
        elif isinstance(obj, (dict, list)):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        else:
            body = str(obj).encode("utf-8")
        extra = extra or {}
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # extra 里可覆盖 Cache-Control（静态资源用 no-cache + ETag 协商），避免重复头
        if "Cache-Control" not in extra:
            self.send_header("Cache-Control", "no-store")
        # 2027-01-01 安全响应头：本地服务也按浏览器最佳实践收口
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if content_type.startswith("text/html"):
            # 前端脚本全部外置到 /web/app.js，CSP 可以禁掉内联脚本
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'")
        for key, value in extra.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n < 0 or n > _MAX_BODY:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def _drain_body(self):
        """拒绝请求前把已声明的小请求体读掉：Windows 上不读完就关连接会发 RST，
        客户端读响应时可能收到 ConnectionAbortedError（而不是干净的 403）。"""
        try:
            n = int(self.headers.get("Content-Length", 0))
        except (TypeError, ValueError):
            return
        if 0 < n <= _MAX_BODY:
            try:
                self.rfile.read(n)
            except OSError:
                pass

    def _serve_static(self, raw_name):
        """提供 /web/ 下的前端静态资源：仅限白名单扩展名与单层文件名，防目录穿越。"""
        name = urllib.parse.unquote(raw_name or "")
        if (not name or "/" in name or "\\" in name or ".." in name
                or not re.match(r"^[A-Za-z0-9_.-]+$", name)):
            self._send(404, {"error": "not found"})
            return
        ctype = _STATIC_TYPES.get(os.path.splitext(name)[1].lower())
        if not ctype:
            self._send(404, {"error": "not found"})
            return
        full = os.path.join(WEB_DIR, name)
        try:
            st = os.stat(full)
        except OSError:
            self._send(404, {"error": "not found"})
            return
        cached = _STATIC_CACHE.get(name)
        if not cached or cached[0] != st.st_mtime or cached[1] != st.st_size:
            try:
                with open(full, "rb") as f:
                    body = f.read()
            except OSError:
                self._send(404, {"error": "not found"})
                return
            cached = (st.st_mtime, st.st_size, body)
            _STATIC_CACHE[name] = cached
        etag = 'W/"%d-%d"' % (int(st.st_mtime), st.st_size)
        if (self.headers.get("If-None-Match") or "").strip() == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            return
        # 改完刷新即生效：no-cache + ETag 协商，不靠强缓存
        self._send(200, cached[2], ctype,
                   extra={"ETag": etag, "Cache-Control": "no-cache"})

    def do_GET(self):
        cfg = load_config()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._send(200, read_index(), "text/html; charset=utf-8")
            return
        if path.startswith("/web/"):
            self._serve_static(path[len("/web/"):])
            return
        if path == "/api/health":
            # 2027-01-01：默认精简（第 15 秒轮询用）；?full=1 回完整版（含 name/desc/path）
            qs = urllib.parse.parse_qs(parsed.query)
            full = (qs.get("full") or [""])[0] in ("1", "true")
            self._send(200, health(cfg) if full else health_brief(cfg))
            return
        if path == "/api/dashboard":
            # 2026-12-06：今日概况（只读聚合，不启动、不写盘）
            try:
                self._send(200, dashboard(cfg))
            except Exception as exc:  # 聚合失败也不影响主页面
                self._send(200, {"error": str(exc)[:200]})
            return
        if path == "/api/ping":
            # 2027-01-01：旧版这里调 health(cfg) 只为取时间，实测 260ms；现在直接回
            self._send(200, {"ok": True,
                             "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
            return
        if path == "/api/workflow":
            # 2027-01-01：写作流水线定义（单一事实来源），前端不再硬编码阶段表
            wf = workflow.workflow_definition()
            wf["hard_gates"] = bool(cfg["meta"].get("hard_gates"))
            self._send(200, wf)
            return
        if path == "/api/version":
            self._send(200, {"name": cfg.get("meta", {}).get("name", "科研工作台"),
                             "version": "3", "api": 3,
                             "features": ["workflow", "notes", "gates", "brief-health",
                                          "static-web"]})
            return
        if path == "/api/tools":
            # 2026-12-04：技能选型罗盘随工具表一起下发。
            # compass 是「文章六类 → 本机已有技能」的静态知识，不是可启动工具，
            # 因此不进 tools 登记表、不参与 --check 的路径体检。
            self._send(200, {"stages": cfg["stages"], "tools": cfg["tools"],
                             "compass": cfg.get("compass")})
            return
        if path == "/api/pipeline":
            # 2026-12-06：支持 ?project=名称 切换课题；不带参数读当前课题
            qs = urllib.parse.parse_qs(parsed.query)
            project = (qs.get("project") or [None])[0]
            try:
                self._send(200, load_pipeline_state(project))
            except ValueError as exc:
                self._send(400, {"ok": False, "error": str(exc)})
            return
        if path in ("/api/ops", "/api/ops/export"):
            # 2026-12-25：运行指挥台只读快照（今日待办 / 遥测 / 隔离复核 / 资产）
            try:
                snap = ops_snapshot(cfg)
                if path == "/api/ops/export":
                    # 导出附带完整课题进度 state，使备份文件可直接用于「导入恢复」
                    snap["state"] = _normalize_state(_read_state_raw())
                self._send(200, snap)
            except Exception as exc:
                self._send(200, {"error": str(exc)[:200]})
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        # 2026-12-03 安全加固（防 DNS rebinding / 跨站驱动启动）：
        # 写操作只接受本机页面发起的请求。2027-01-01 修正：旧版只认配置里的
        # 127.0.0.1:端口，用户用 http://localhost:8777 打开页面时 Origin 为
        # localhost:8777 会被 403，导致所有按钮静默失败——现在环回三种写法都认。
        host = (self.headers.get("Host") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip().lower()
        cfg = load_config()
        port = int(cfg["meta"].get("port", 8777))
        if not _host_header_ok(host, port):
            self._drain_body()
            self._send(403, {"ok": False, "error": "Host 非本机服务地址，已拒绝"})
            return
        if origin and not _origin_allowed(origin, port):
            self._drain_body()
            self._send(403, {"ok": False, "error": "来源不是本机页面，已拒绝"})
            return
        try:
            body_len = int(self.headers.get("Content-Length", 0))
        except ValueError:
            body_len = 0
        if body_len > _MAX_BODY:
            self._send(413, {"ok": False, "error": "请求体超过 2 MB 上限"})
            return
        path = urllib.parse.urlparse(self.path).path
        data = self._body()
        if path == "/api/launch":
            wanted = data.get("id", "")
            table = {t["id"]: t for t in cfg["tools"]}
            if wanted not in table:
                self._send(404, {"ok": False, "error": "未登记的工具: " + str(wanted)})
                return
            try:
                self._send(200, launch(table[wanted]))
            except Exception as exc:
                self._send(500, {"ok": False, "error": str(exc)})
            return
        if path == "/api/pipeline":
            # 2026-12-06：按课题保存（白名单键 + 布尔值 + 原子写）
            # 2027-01-01：可选 notes（每阶段证据/备注）；不传则保留原备注
            try:
                notes = data.get("notes") if "notes" in data else None
                hard = bool(cfg["meta"].get("hard_gates"))
                saved = save_pipeline_state(data.get("stages"),
                                            data.get("project"), notes,
                                            hard_gates=hard)
            except (ValueError, TypeError, OSError) as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, dict(saved, ok=True))
            return
        if path == "/api/ops/action":
            # 2026-12-25：受控动作（复核决定 / 失败队列补入 / 课题管理），沿用上方本机来源校验
            try:
                self._send(200, ops_action(data))
            except (ValueError, TypeError, OSError) as exc:
                self._send(400, {"ok": False, "error": str(exc)[:200]})
            return
        self._send(404, {"error": "not found"})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def config_issues(cfg):
    """静态一致性检查：重复 id / 非法 stage / 缺字段。

    这两类问题不会让路径体检报错，却会静默吞掉功能：
    - 重复 id：/api/launch 的字典推导式后者覆盖前者；
    - 非法 stage：前端 renderTools 找不到 data-grid 就直接 return，卡片不显示。
    2026-12-04 补上，避免「体检全绿但卡片消失」这类隐蔽问题。
    """
    issues = []
    stage_ids = set(s["id"] for s in cfg.get("stages", []))
    seen = {}
    for t in cfg.get("tools", []):
        tid = str(t.get("id", ""))
        name = t.get("name", tid)
        if not tid:
            issues.append("缺 id 的工具: " + str(name))
        elif tid in seen:
            issues.append("重复 id: %s（%s / %s）" % (tid, seen[tid], name))
        else:
            seen[tid] = name
        if t.get("stage") not in stage_ids:
            issues.append("非法 stage: %s（%s），卡片会被前端静默丢弃" % (t.get("stage"), name))
    return issues


def check_mode(cfg):
    report = health(cfg)
    rows = report["tools"]
    width = max(len(t["name"]) for t in rows)
    print("=" * 64)
    print("  科研工作台 · 只读体检")
    print("  " + report["time"] + "  共 %d 项登记" % len(rows))
    print("=" * 64)
    for t in rows:
        print("  [%s] %-*s  %s" % ("OK  " if t["ok"] else "MISS", width, t["name"], t["path"]))
    bad = [t["name"] for t in rows if not t["ok"]]
    issues = config_issues(cfg)
    print("-" * 64)
    print("  结果: %d/%d 可用" % (len(rows) - len(bad), len(rows)))
    if bad:
        print("  缺失: " + "、".join(bad))
    if issues:
        print("  配置一致性问题 %d 项:" % len(issues))
        for msg in issues:
            print("    ! " + msg)
    else:
        print("  配置一致性: id 无重复、stage 全部合法、罗盘 %d 类已挂载"
              % len(cfg.get("compass", {}).get("categories", [])))
    print("  本次只读取路径，未启动任何程序、未改动任何配置。")
    return 0 if not bad and not issues else 1


def main():
    cfg = load_config()
    if "--check" in sys.argv:
        sys.exit(check_mode(cfg))
    host = cfg["meta"].get("host", "127.0.0.1")
    port = int(cfg["meta"].get("port", 8777))
    # 2026-12-07 安全加固：do_POST 的 Origin/Host 校验以「服务绑在环回地址」
    # 为前提——一旦配成 0.0.0.0 / 局域网 IP，同网段任意页面都能伪造 Host 头
    # 绕过校验驱动启动。设计上数据不出本机，这里把前提钉死：非环回直接拒启。
    allowed_hosts = ("127.0.0.1", "localhost", "::1")
    if host not in allowed_hosts:
        print("拒绝启动：host=%s 不是环回地址。" % host)
        print("工作台只监听本机（127.0.0.1 / localhost / ::1），不对外暴露。")
        print("如需局域网访问，请改用反向代理并自行承担来源校验责任。")
        sys.exit(3)
    if port_in_use(port):
        # 2026-12-06：先探测再绑定。Windows 下 SO_REUSEADDR 允许多个进程
        # 绑同一端口，不先判断就会开出两个实例互相抢请求。
        print("端口 %d 已被占用，工作台可能已经在运行。" % port)
        print("直接打开 http://%s:%d/ 即可使用。" % (host, port))
        sys.exit(2)
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    try:
        server = Server((host, port), Handler)
    except OSError:
        # 2026-12-06：端口被占用时给一句人话，不再抛整段 traceback
        print("端口 %d 已被占用，工作台可能已经在运行。" % port)
        print("直接打开 http://%s:%d/ ；若要强制重启，先关掉原来那个控制台窗口。" % (host, port))
        sys.exit(2)
    print("=" * 64)
    print("  科研工作台已启动")
    print("  打开地址: http://%s:%d/" % (host, port))
    print("  配置文件: %s" % CONFIG_PATH)
    print("  停止服务: 关闭窗口或 Ctrl+C")
    print("=" * 64)
    if "--no-browser" not in sys.argv:
        webbrowser.open_new_tab("http://%s:%d/" % (host, port))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止。")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
