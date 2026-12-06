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
import socketserver
import subprocess
import sys
import tempfile
import threading
import urllib.parse
import webbrowser
import socket
import time

BASE = os.path.dirname(os.path.abspath(__file__))
_RELAUNCH = {}
CONFIG_PATH = os.path.join(BASE, "config.json")
INDEX_PATH = os.path.join(BASE, "index.html")
# 2026-12-03 优化：配置按 mtime 缓存（参照 gethomepage 的配置热加载思路），
# 改 config.json 立即生效，同时避免每个请求都重读磁盘
_CFG_CACHE = {"mtime": None, "cfg": None}

# 2026-12-03 优化：写作进度上云——10 阶段勾选存服务端 state.json（原子写），
# 清浏览器缓存 / 换浏览器不丢失；file:// 静态预览仍由前端 localStorage 兜底
STATE_PATH = os.path.join(BASE, "state.json")
_STATE_LOCK = threading.Lock()
_STAGE_KEY_RE = re.compile(r"^[A-Za-z0-9_\-]{1,32}$")


def load_pipeline_state():
    """读取进度（返回 {"stages": {...}, "saved_at": ts}）。"""
    with _STATE_LOCK:
        try:
            with open(STATE_PATH, "r", encoding="utf-8") as f:
                obj = json.load(f)
        except (OSError, ValueError):
            return {"stages": {}}
    if not isinstance(obj, dict) or not isinstance(obj.get("stages"), dict):
        return {"stages": {}}
    return obj


def save_pipeline_state(stages):
    """校验并原子写入进度。键只允许白名单字符、值必须布尔，返回 saved_at。"""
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
    payload = json.dumps({"stages": clean, "saved_at": time.time()},
                         ensure_ascii=False).encode("utf-8")
    if len(payload) > 16384:
        raise ValueError("状态体积超过上限")
    fd, tmp = tempfile.mkstemp(dir=BASE, prefix=".state-", suffix=".tmp")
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
    return json.loads(payload.decode("utf-8"))["saved_at"]


def load_config():
    try:
        mtime = os.path.getmtime(CONFIG_PATH)
    except OSError:
        mtime = None
    if _CFG_CACHE["cfg"] is None or _CFG_CACHE["mtime"] != mtime:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            _CFG_CACHE["cfg"] = json.load(f)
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


def health(cfg):
    # 2026-12-03 优化（借鉴 gethomepage siteMonitor）：登记了 check_port 的服务
    # 额外探测运行状态，页面直接显示「运行中」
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
                "running": (port_in_use(t["check_port"])
                            if t.get("check_port") and tool_ok(t) else False),
            }
            for t in cfg["tools"]
        ],
    }


def port_in_use(port):
    s = socket.socket()
    s.settimeout(0.25)
    try:
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    finally:
        s.close()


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
    return {"ok": True, "id": tid, "name": tool["name"]}


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print("[%s] %s" % (datetime.datetime.now().strftime("%H:%M:%S"), fmt % args))

    def _send(self, code, obj, content_type="application/json; charset=utf-8"):
        if isinstance(obj, bytes):
            body = obj
        elif isinstance(obj, (dict, list)):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        else:
            body = str(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return {}

    def do_GET(self):
        cfg = load_config()
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            with open(INDEX_PATH, "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
            return
        if path == "/api/health":
            self._send(200, health(cfg))
            return
        if path == "/api/ping":
            self._send(200, {"ok": True, "time": health(cfg)["time"]})
            return
        if path == "/api/tools":
            # 2026-12-04：技能选型罗盘随工具表一起下发。
            # compass 是「文章六类 → 本机已有技能」的静态知识，不是可启动工具，
            # 因此不进 tools 登记表、不参与 --check 的路径体检。
            self._send(200, {"stages": cfg["stages"], "tools": cfg["tools"],
                             "compass": cfg.get("compass")})
            return
        if path == "/api/pipeline":
            # 2026-12-03：写作进度读取（前端启动时拉取）
            self._send(200, load_pipeline_state())
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        # 2026-12-03 安全加固（防 DNS rebinding / 跨站驱动启动）：
        # 写操作只接受本机页面发起的请求（Origin/Host 必须是环回地址）
        origin = (self.headers.get("Origin") or "").strip().lower()
        host = (self.headers.get("Host") or "").strip().lower()
        cfg = load_config()
        allowed = "%s:%s" % (cfg["meta"].get("host", "127.0.0.1"),
                             cfg["meta"].get("port", 8777))
        if origin and not origin.endswith("://" + allowed):
            self._send(403, {"ok": False, "error": "来源不是本机页面，已拒绝"})
            return
        if not origin and host != allowed:
            self._send(403, {"ok": False, "error": "Host 非本机服务地址，已拒绝"})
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
            # 2026-12-03：写作进度保存（白名单键 + 布尔值 + 原子写）
            try:
                saved_at = save_pipeline_state(data.get("stages"))
            except (ValueError, TypeError, OSError) as exc:
                self._send(400, {"ok": False, "error": str(exc)})
                return
            self._send(200, {"ok": True, "saved_at": saved_at})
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
    if sys.stdout.encoding and sys.stdout.encoding.lower() != "utf-8":
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    server = Server((host, port), Handler)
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
