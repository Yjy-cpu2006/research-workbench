# -*- coding: utf-8 -*-
"""
科研工作台 · 扩展测试覆盖

在 test_workbench.py / test_daily_watch.py 基础上补充未覆盖的关键路径：

workbench.py：
- Handler.do_POST 来源校验（防 DNS rebinding / 跨站驱动启动，安全关键）
- launch 白名单启动器：防抖 / check_port / 各 kind 分支 / 路径校验
- dashboard 只读聚合：缺失数据源容错、雷达解析

daily_watch.py：
- _ensure_day_collection：查/建日期子分类
- _write_thought_note：思路笔记写入（成功/失败/无 key）
- save_state：状态落盘
- _ensure_ollama：在线/离线探测与拉起

全部用标准库 mock，不触发真实网络、外部服务或本机路径。

运行：
    python -m unittest test_coverage -v
"""
import datetime
import io
import json
import os
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

import workbench
import daily_watch


def _mcp_ok(text):
    """构造 MCP 成功响应。"""
    return {"result": {"content": [{"text": text}]}}


def _rmtree(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)


# ────────────────────────── Handler 来源校验 ──────────────────────────

def _make_handler(headers, path="/api/launch"):
    """构造一个最小可用的 Handler 实例，捕获 _send 的响应码。"""
    h = workbench.Handler.__new__(workbench.Handler)
    h.headers = headers
    h.path = path
    h.rfile = io.BytesIO(b"")
    h._code = []
    h._sent = []

    def _send(code, obj, ct="application/json; charset=utf-8"):
        h._code.append(code)
        h._sent.append(obj)
    h._send = _send
    return h


_CFG = {"meta": {"host": "127.0.0.1", "port": 8777}, "tools": []}


class TestHandlerOrigin(unittest.TestCase):
    """do_POST 来源校验：只接受本机页面发起的写操作。"""

    def test_remote_origin_rejected(self):
        h = _make_handler({"Origin": "http://evil.com",
                           "Host": "127.0.0.1:8777"})
        with mock.patch.object(workbench, "load_config", return_value=_CFG):
            h.do_POST()
        self.assertEqual(h._code[0], 403)

    def test_local_origin_accepted(self):
        h = _make_handler({"Origin": "http://127.0.0.1:8777",
                           "Host": "127.0.0.1:8777"})
        with mock.patch.object(workbench, "load_config", return_value=_CFG):
            h.do_POST()
        # 本地来源放行 → 继续 → 无 id → 404（非 403）
        self.assertNotEqual(h._code[0], 403)
        self.assertEqual(h._code[0], 404)

    def test_no_origin_bad_host_rejected(self):
        h = _make_handler({"Host": "evil.com"})
        with mock.patch.object(workbench, "load_config", return_value=_CFG):
            h.do_POST()
        self.assertEqual(h._code[0], 403)

    def test_no_origin_good_host_accepted(self):
        h = _make_handler({"Host": "127.0.0.1:8777"})
        with mock.patch.object(workbench, "load_config", return_value=_CFG):
            h.do_POST()
        self.assertNotEqual(h._code[0], 403)


# ────────────────────────── launch 白名单启动器 ──────────────────────────

class TestLaunch(unittest.TestCase):
    """launch：防抖 / check_port / 各 kind 分支 / 路径校验。"""

    def setUp(self):
        workbench._RELAUNCH.clear()

    def test_url_local_scheme(self):
        tool = {"id": "x", "name": "X", "kind": "url",
                "path": "https://example.com"}
        if not hasattr(os, "startfile"):
            self.skipTest("os.startfile 是 Windows 专属 API")
        with mock.patch("workbench.os.startfile") as sf:
            r = workbench.launch(tool)
        self.assertTrue(r["ok"])
        sf.assert_called_once_with("https://example.com")

    def test_url_bad_scheme_rejected(self):
        tool = {"id": "x", "name": "X", "kind": "url",
                "path": "javascript:alert(1)"}
        with self.assertRaises(RuntimeError):
            workbench.launch(tool)

    def test_exe_branch(self):
        tool = {"id": "x", "name": "X", "kind": "exe", "path": "D:/x.exe"}
        with mock.patch.object(workbench, "tool_ok", return_value=True), \
             mock.patch("workbench.subprocess.Popen") as p:
            r = workbench.launch(tool)
        self.assertTrue(r["ok"])
        p.assert_called_once()

    def test_python_script_branch(self):
        tool = {"id": "x", "name": "X", "kind": "python_script",
                "path": "D:/p.py", "interpreter": "D:/py.exe",
                "args": ["--a"], "cwd": "D:/"}
        with mock.patch.object(workbench, "tool_ok", return_value=True), \
             mock.patch("workbench.subprocess.Popen") as p:
            r = workbench.launch(tool)
        self.assertTrue(r["ok"])
        args = p.call_args[0][0]
        self.assertEqual(args, ["D:/py.exe", "D:/p.py", "--a"])

    def test_unknown_kind_rejected(self):
        tool = {"id": "x", "name": "X", "kind": "weird", "path": "D:/x"}
        with mock.patch.object(workbench, "tool_ok", return_value=True):
            with self.assertRaises(RuntimeError):
                workbench.launch(tool)

    def test_bad_path_rejected(self):
        tool = {"id": "x", "name": "X", "kind": "exe", "path": "D:/不存在"}
        with mock.patch.object(workbench, "tool_ok", return_value=False):
            with self.assertRaises(RuntimeError):
                workbench.launch(tool)

    def test_check_port_already_running(self):
        tool = {"id": "x", "name": "X", "kind": "exe",
                "path": "D:/x.exe", "check_port": 8776}
        with mock.patch.object(workbench, "port_in_use", return_value=True), \
             mock.patch.object(workbench, "tool_ok", return_value=True):
            r = workbench.launch(tool)
        self.assertTrue(r["already"])
        self.assertIn("已在运行", r["message"])

    def test_debounce_second_launch_blocked(self):
        if not hasattr(os, "startfile"):
            self.skipTest("os.startfile 是 Windows 专属 API")
        tool = {"id": "x", "name": "X", "kind": "url",
                "path": "https://e.com"}
        with mock.patch("workbench.os.startfile"), \
             mock.patch.object(workbench, "tool_ok", return_value=True):
            workbench.launch(tool)
            with self.assertRaises(RuntimeError):
                workbench.launch(tool)


# ────────────────────────── dashboard 只读聚合 ──────────────────────────

class TestDashboard(unittest.TestCase):
    """dashboard：缺失数据源容错、雷达解析，不联网不写盘。"""

    def test_empty_ops_no_error(self):
        r = workbench.dashboard({"meta": {"ops": {}}})
        self.assertIn("generated_at", r)
        # 缺失数据源不报错、少显示
        self.assertNotIn("radar", r)
        self.assertNotIn("memory", r)
        self.assertNotIn("skills", r)

    def test_radar_parsed(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_rmtree, tmp)
        (tmp / "digest").mkdir()
        today = datetime.date.today().isoformat()
        (tmp / "state.json").write_text(
            json.dumps({"keys": {"a": today},
                        "updated_at": "2026-12-07T12:00:00"}),
            encoding="utf-8")
        (tmp / "digest" / "digest.md").write_text(
            "# 每日文献雷达 · 2026-12-07\n运行 12:00 ｜ 新增 1 篇\n",
            encoding="utf-8")
        cfg = {"meta": {"ops": {"radar_dir": str(tmp), "disk": "D:\\"}}}
        r = workbench.dashboard(cfg)
        self.assertIn("radar", r)
        self.assertEqual(r["radar"]["today_new"], 1)
        self.assertEqual(r["radar"]["seen_total"], 1)
        self.assertEqual(r["radar"]["digest"]["date"], "2026-12-07")
        self.assertEqual(r["radar"]["digest"]["new_count"], 1)

    def test_radar_dir_missing_tolerant(self):
        # radar_dir 配了但指向不存在路径：不报错，radar 显示但数据为空
        cfg = {"meta": {"ops": {"radar_dir": "D:/不存在的雷达目录"}}}
        r = workbench.dashboard(cfg)
        self.assertIn("radar", r)
        self.assertEqual(r["radar"]["today_new"], 0)
        self.assertIsNone(r["radar"]["digest"])


# ────────────────────────── daily_watch 剩余函数 ──────────────────────────

class TestEnsureDayCollection(unittest.TestCase):
    """_ensure_day_collection：查/建日期子分类。"""

    def test_existing_subcollection(self):
        def mcp(name, args, retries=1):
            if name == "get_subcollections":
                return _mcp_ok(json.dumps(
                    [{"name": "2026-12-07", "key": "K1"}]))
            return {}
        with mock.patch("daily_watch._mcp_call", side_effect=mcp), \
             mock.patch("daily_watch.log"):
            self.assertEqual(
                daily_watch._ensure_day_collection("PARENT", "2026-12-07"),
                "K1")

    def test_creates_missing_subcollection(self):
        def mcp(name, args, retries=1):
            if name == "get_subcollections":
                return _mcp_ok("[]")
            if name == "create_collection":
                return _mcp_ok(json.dumps({"key": "NEW"}))
            return {}
        with mock.patch("daily_watch._mcp_call", side_effect=mcp), \
             mock.patch("daily_watch.log"):
            self.assertEqual(
                daily_watch._ensure_day_collection("PARENT", "2026-12-07"),
                "NEW")

    def test_failure_returns_none(self):
        def mcp(name, args, retries=1):
            raise RuntimeError("mcp down")
        with mock.patch("daily_watch._mcp_call", side_effect=mcp), \
             mock.patch("daily_watch.log"):
            self.assertIsNone(
                daily_watch._ensure_day_collection("PARENT", "2026-12-07"))


class TestWriteThoughtNote(unittest.TestCase):
    """_write_thought_note：思路笔记写入。"""

    def _paper(self):
        return {"judgment": {"verdict": "keep", "novelty": "n",
                             "evidence": "e", "detractor": "d", "why": "w"},
                "fulltext": {"path": "p"}}

    def test_success(self):
        def mcp(name, args, retries=1):
            if name == "write_note":
                return _mcp_ok("{}")
            return {}
        with mock.patch("daily_watch._mcp_call", side_effect=mcp), \
             mock.patch("daily_watch.log"):
            self.assertTrue(daily_watch._write_thought_note("ITEM1", self._paper()))

    def test_no_item_key(self):
        with mock.patch("daily_watch.log"):
            self.assertFalse(daily_watch._write_thought_note(None, self._paper()))

    def test_no_judgment(self):
        with mock.patch("daily_watch.log"):
            self.assertFalse(daily_watch._write_thought_note("ITEM1", {"judgment": {}}))

    def test_write_error(self):
        def mcp(name, args, retries=1):
            if name == "write_note":
                return {"result": {"isError": True, "content": []}}
            return {}
        with mock.patch("daily_watch._mcp_call", side_effect=mcp), \
             mock.patch("daily_watch.log"):
            self.assertFalse(daily_watch._write_thought_note("ITEM1", self._paper()))


class TestSaveState(unittest.TestCase):
    """save_state：状态落盘到 tasks_state/。"""

    def test_writes_state(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(_rmtree, tmp)
        with mock.patch.object(daily_watch, "STATE_DIR", tmp):
            daily_watch.save_state({"task": "daily_watch", "status": "ok"})
            data = json.loads(
                (tmp / "daily_watch_state.json").read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "ok")


class TestEnsureOllama(unittest.TestCase):
    """_ensure_ollama：在线探测与离线拉起。"""

    def test_online(self):
        with mock.patch("urllib.request.urlopen") as u:
            u.return_value.read.return_value = b"[]"
            self.assertTrue(daily_watch._ensure_ollama())

    def test_offline_unrecoverable(self):
        # urlopen 始终失败，Popen 拉起后仍失败 → 返回 False
        with mock.patch("urllib.request.urlopen",
                        side_effect=Exception("no ollama")), \
             mock.patch("daily_watch.subprocess.Popen"), \
             mock.patch("daily_watch.log"), \
             mock.patch("daily_watch.time.sleep"):
            self.assertFalse(daily_watch._ensure_ollama())


if __name__ == "__main__":
    unittest.main(verbosity=2)
