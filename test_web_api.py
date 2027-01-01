# -*- coding: utf-8 -*-
"""test_web_api.py —— 本地 HTTP 服务集成测试（真实 socket + 临时状态目录）。

覆盖 2027-01-01 v3 改造点：
- 页面外链静态资源 + 安全响应头 + 隐藏 Python 版本
- /web/ 静态资源白名单与目录穿越拒绝、ETag/304
- /api/ping、/api/health 轻量版（与 ?full=1）的响应形状与耗时
- /api/workflow 阶段定义下发
- /api/pipeline 读写备注、门禁计算、非法备注 400、旧客户端不传 notes 时保留原备注
- Host / Origin 校验：localhost 来源放行（修复），伪造来源 403，超大请求体 413
- /api/ops/action 的课题重命名 / 删除 / 至少保留一个课题
全部只读临时目录，不触碰真实 state.json、tasks_state 与审计日志。
"""
import http.client
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import workbench


class WebApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="wb_api_")
        cls.orig_state = workbench.STATE_PATH
        workbench.STATE_PATH = os.path.join(cls.tmp, "state.json")
        cls.cfg = {
            "meta": {"name": "测试台", "version": 1, "host": "127.0.0.1", "port": 0},
            "stages": [{"id": "input", "name": "输入层"}],
            "tools": [
                {"id": "t-url", "name": "在线示例", "stage": "input", "kind": "url",
                 "path": "https://example.com", "desc": "只校验 scheme"},
                {"id": "t-missing", "name": "缺失文件", "stage": "input", "kind": "file",
                 "path": os.path.join(cls.tmp, "nope.txt"), "desc": "不存在"},
            ],
            "compass": {},
        }
        cls._patches = [
            mock.patch.object(workbench, "load_config", return_value=cls.cfg),
            mock.patch.object(workbench._wp, "STATE_DIR", Path(cls.tmp)),
            mock.patch.object(workbench, "_OPS_AUDIT", os.path.join(cls.tmp, "ops.jsonl")),
            mock.patch.object(workbench.Handler, "log_message", lambda *a, **k: None),
        ]
        for p in cls._patches:
            p.start()
        cls.server = workbench.Server(("127.0.0.1", 0), workbench.Handler)
        cls.port = cls.server.server_address[1]
        cls.cfg["meta"]["port"] = cls.port
        cls.origin = "http://127.0.0.1:%d" % cls.port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join(timeout=5)
        for p in reversed(cls._patches):
            p.stop()
        workbench.STATE_PATH = cls.orig_state
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        # 每个用例从空状态开始
        p = Path(self.tmp) / "state.json"
        if p.exists():
            p.unlink()

    # ── 工具 ──
    def _req(self, method, path, body=None, headers=None, origin=None, host=None):
        hdrs = {}
        if origin is not None:
            hdrs["Origin"] = origin
        if host is not None:
            hdrs["Host"] = host
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        hdrs.update(headers or {})
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=data, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            h = {k.lower(): v for k, v in resp.getheaders()}
            return resp.status, h, raw
        finally:
            conn.close()

    def _json(self, method, path, body=None, **kw):
        code, hdrs, raw = self._req(method, path, body=body, **kw)
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            data = None
        return code, hdrs, data

    def _post(self, path, body, **kw):
        kw.setdefault("origin", self.origin)
        return self._json("POST", path, body=body, **kw)

    # ── 页面与静态资源 ──
    def test_index_links_assets_and_security_headers(self):
        code, hdrs, raw = self._req("GET", "/")
        body = raw.decode("utf-8")
        self.assertEqual(code, 200)
        self.assertIn('href="web/app.css"', body)
        self.assertIn('src="web/app.js"', body)
        self.assertNotIn("<style>", body)
        self.assertNotIn("alert(", body)
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("referrer-policy"), "no-referrer")
        csp = hdrs.get("content-security-policy", "")
        self.assertIn("script-src 'self'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        # Server 头不再暴露 Python 版本
        self.assertNotIn("Python", hdrs.get("server", ""))

    def test_static_assets_and_etag(self):
        code, hdrs, raw = self._req("GET", "/web/app.css")
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "text/css; charset=utf-8")
        self.assertGreater(len(raw), 1000)
        code, hdrs, raw = self._req("GET", "/web/app.js")
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("content-type"), "text/javascript; charset=utf-8")
        etag = hdrs.get("etag")
        self.assertTrue(etag)
        code, hdrs2, raw2 = self._req("GET", "/web/app.js",
                                      headers={"If-None-Match": etag})
        self.assertEqual(code, 304)
        self.assertEqual(raw2, b"")

    def test_static_whitelist_and_traversal_rejected(self):
        for bad in ("/web/../config.json", "/web/%2e%2e%2fconfig.json",
                    "/web/..%5cconfig.json", "/web/evil.exe", "/web/nope.js",
                    "/web/sub/app.js", "/web/"):
            code, _, _ = self._req("GET", bad)
            self.assertEqual(code, 404, bad)

    # ── 探活与健康 ──
    def test_ping_is_fast_and_plain(self):
        t0 = time.perf_counter()
        code, _, data = self._json("GET", "/api/ping")
        dt = time.perf_counter() - t0
        self.assertEqual(code, 200)
        self.assertTrue(data["ok"])
        self.assertIn("time", data)
        # 旧版调完整 health() 串行探端口约 0.26s；新版应 < 0.1s
        self.assertLess(dt, 0.1, "ping 耗时 %.3fs" % dt)

    def test_health_brief_and_full(self):
        code, _, data = self._json("GET", "/api/health")
        self.assertEqual(code, 200)
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["ok_count"], 1)
        self.assertEqual(len(data["tools"]), 2)
        for row in data["tools"]:
            self.assertEqual(set(row), {"id", "ok", "running"})
        by_id = {r["id"]: r for r in data["tools"]}
        self.assertTrue(by_id["t-url"]["ok"])
        self.assertFalse(by_id["t-missing"]["ok"])
        code, _, full = self._json("GET", "/api/health?full=1")
        self.assertEqual(code, 200)
        self.assertEqual(full["tools"][0]["name"], "在线示例")
        self.assertIn("path", full["tools"][0])

    def test_version_endpoint(self):
        code, _, data = self._json("GET", "/api/version")
        self.assertEqual(code, 200)
        self.assertEqual(data["version"], "3")
        self.assertIn("workflow", data["features"])

    def test_workflow_endpoint(self):
        code, _, wf = self._json("GET", "/api/workflow")
        self.assertEqual(code, 200)
        self.assertEqual(len(wf["stages"]), 18)
        gates = [s for s in wf["stages"] if s.get("gate")]
        self.assertEqual([g["id"] for g in gates], ["g5", "g8"])
        self.assertIn("s1", gates[0]["requires"])
        # 默认（config.meta.hard_gates 未设置）为软门禁
        self.assertFalse(wf["hard_gates"])

    # ── 硬门禁（config.meta.hard_gates=true） ──
    def test_hard_gate_blocks_new_check_via_http(self):
        self.cfg["meta"]["hard_gates"] = True
        self.addCleanup(self.cfg["meta"].pop, "hard_gates", None)
        # 只勾 s1~s4 就想勾 g5 → 400，state 不变
        code, _, res = self._post("/api/pipeline", {
            "project": "H1",
            "stages": {"s1": True, "s2": True, "s3": True, "s4": True, "g5": True}})
        self.assertEqual(code, 400)
        self.assertIn("硬门禁", res["error"])
        _, _, st = self._json("GET", "/api/pipeline?project=H1")
        self.assertEqual(st["stages"], {})
        # 前置全部齐全后可以勾
        full = {sid: True for sid in ("s1", "s2", "s3", "s4",
                                      "x1", "x2", "x3", "x4", "x5", "x6", "x7", "x8", "g5")}
        code, _, ok = self._post("/api/pipeline", {"project": "H1", "stages": full})
        self.assertEqual(code, 200)
        self.assertTrue(ok["ok"])
        # workflow 端点此时应上报硬门禁开启
        _, _, wf = self._json("GET", "/api/workflow")
        self.assertTrue(wf["hard_gates"])

    def test_hard_gate_allows_legacy_checked_state(self):
        self.cfg["meta"]["hard_gates"] = True
        self.addCleanup(self.cfg["meta"].pop, "hard_gates", None)
        # 先在软门禁下制造「g5 已勾但前置缺失」的旧数据
        self.cfg["meta"]["hard_gates"] = False
        code, _, res = self._post("/api/pipeline", {
            "project": "H2", "stages": {"g5": True}})
        self.assertEqual(code, 200)
        self.cfg["meta"]["hard_gates"] = True
        # 硬门禁下原样保存（不改门禁勾选）→ 放行，不 brick 旧数据
        code, _, res2 = self._post("/api/pipeline", {
            "project": "H2", "stages": {"g5": True}})
        self.assertEqual(code, 200)
        self.assertTrue(res2["ok"])
        # 取消勾选也放行
        code, _, res3 = self._post("/api/pipeline", {"project": "H2", "stages": {}})
        self.assertEqual(code, 200)

    # ── 流水线状态 / 备注 / 门禁 ──
    def test_pipeline_roundtrip_with_notes_and_gates(self):
        code, _, res = self._post("/api/pipeline", {
            "project": "P1",
            "stages": {"s1": True, "s2": True},
            "notes": {"s1": "  证据 A  ", "s3": "   "},
        })
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["notes_count"], 1)
        self.assertEqual(res["progress"], {"done": 2, "total": 18})
        gates = {g["id"]: g for g in res["gates"]}
        self.assertFalse(gates["g5"]["ready"])
        self.assertIn("s3", gates["g5"]["missing"])

        code, _, st = self._json("GET", "/api/pipeline?project=P1")
        self.assertEqual(code, 200)
        self.assertEqual(st["stages"], {"s1": True, "s2": True})
        self.assertEqual(st["notes"], {"s1": "证据 A"})
        self.assertEqual(st["progress"], {"done": 2, "total": 18})
        self.assertEqual({g["id"] for g in st["gates"]}, {"g5", "g8"})

        # 旧客户端不传 notes：原备注必须保留
        code, _, res2 = self._post("/api/pipeline", {
            "project": "P1", "stages": {"s1": True}})
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["notes_count"], 1)
        _, _, st2 = self._json("GET", "/api/pipeline?project=P1")
        self.assertEqual(st2["notes"], {"s1": "证据 A"})

        # 显式传空对象才清空备注
        code, _, res3 = self._post("/api/pipeline", {
            "project": "P1", "stages": {"s1": True}, "notes": {}})
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["notes_count"], 0)
        _, _, st3 = self._json("GET", "/api/pipeline?project=P1")
        self.assertEqual(st3["notes"], {})

    def test_pipeline_rejects_bad_notes(self):
        for notes in ({"nope": "x"}, {"s1": "x" * 1001}, {"s1": 5}, ["s1"]):
            code, _, res = self._post("/api/pipeline", {
                "project": "P1", "stages": {}, "notes": notes})
            self.assertEqual(code, 400, notes)
            self.assertFalse(res["ok"])

    # ── 来源校验 ──
    def test_origin_localhost_accepted(self):
        code, _, res = self._post("/api/pipeline", {"project": "L1", "stages": {"s1": True}},
                                  origin="http://localhost:%d" % self.port)
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        _, _, st = self._json("GET", "/api/pipeline?project=L1")
        self.assertEqual(st["project"], "L1")

    def test_origin_and_host_rejections(self):
        code, _, res = self._post("/api/pipeline", {"stages": {}},
                                  origin="http://evil.example")
        self.assertEqual(code, 403)
        self.assertFalse(res["ok"])
        code, _, res = self._post("/api/pipeline", {"stages": {}},
                                  origin="http://127.0.0.1:%d" % (self.port + 1))
        self.assertEqual(code, 403)
        code, _, res = self._post("/api/pipeline", {"stages": {}},
                                  origin="null")
        self.assertEqual(code, 403)
        # Origin 合法但 Host 伪造
        code, _, res = self._post("/api/pipeline", {"stages": {}}, host="evil.example")
        self.assertEqual(code, 403)
        # 带 userinfo 的 Host 也不行
        code, _, res = self._post("/api/pipeline", {"stages": {}},
                                  host="x@127.0.0.1:%d" % self.port)
        self.assertEqual(code, 403)

    def test_oversize_body_413(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("POST", "/api/pipeline")
            conn.putheader("Host", "127.0.0.1:%d" % self.port)
            conn.putheader("Origin", self.origin)
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", str(workbench._MAX_BODY + 1))
            conn.endheaders()
            resp = conn.getresponse()
            self.assertEqual(resp.status, 413)
            resp.read()
        finally:
            conn.close()

    def test_launch_unknown_id_404(self):
        code, _, res = self._post("/api/launch", {"id": "not-registered"})
        self.assertEqual(code, 404)
        self.assertFalse(res["ok"])

    def test_unknown_routes_404(self):
        code, _, _ = self._json("GET", "/api/nope")
        self.assertEqual(code, 404)
        code, _, _ = self._post("/api/nope", {})
        self.assertEqual(code, 404)

    # ── 课题管理（rename / delete） ──
    def test_rename_and_delete_project(self):
        self._post("/api/pipeline", {"project": "A", "stages": {"s1": True},
                                     "notes": {"s1": "A 的证据"}})
        self._post("/api/pipeline", {"project": "B", "stages": {"s2": True}})
        code, _, res = self._post("/api/ops/action", {
            "action": "rename_project", "project": "A", "new_name": "Alpha"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        _, _, st = self._json("GET", "/api/pipeline?project=Alpha")
        self.assertEqual(st["stages"], {"s1": True})
        self.assertEqual(st["notes"], {"s1": "A 的证据"})
        self.assertNotIn("A", st["projects"])
        # 重名 / 同名拒绝
        code, _, bad = self._post("/api/ops/action", {
            "action": "rename_project", "project": "Alpha", "new_name": "B"})
        self.assertFalse(bad["ok"])
        code, _, bad = self._post("/api/ops/action", {
            "action": "rename_project", "project": "Alpha", "new_name": "Alpha"})
        self.assertFalse(bad["ok"])
        # 删除当前课题 B → 自动切到剩余课题
        code, _, dele = self._post("/api/ops/action", {
            "action": "delete_project", "project": "B"})
        self.assertTrue(dele["ok"])
        self.assertEqual(dele["current"], "Alpha")
        self.assertEqual(dele["projects"], ["Alpha"])
        # 最后一个课题不可删
        code, _, last = self._post("/api/ops/action", {
            "action": "delete_project", "project": "Alpha"})
        self.assertFalse(last["ok"])
        self.assertIn("至少保留一个课题", last["error"])
        # 操作留痕写入临时审计日志
        audit = (Path(self.tmp) / "ops.jsonl").read_text(encoding="utf-8")
        self.assertIn("rename_project", audit)
        self.assertIn("delete_project", audit)
        # 备份文件落在临时 STATE_DIR
        backups = list(Path(self.tmp).glob("state_backup_*.json"))
        self.assertGreaterEqual(len(backups), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
