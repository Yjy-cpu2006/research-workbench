# -*- coding: utf-8 -*-
"""
科研工作台 · 单元测试

设计原则：
- 只用标准库 unittest，不引入第三方依赖，与工作台「无第三方依赖」一致；
- 纯函数（状态规范化 / 课题名校验 / digest 解析 / 配置一致性）直接测，不碰文件系统；
- 涉及读写 state.json 的，用临时文件隔离，测试后自动清理，不污染真实 state.json。

运行：
    python -m unittest test_workbench -v
    python test_workbench.py
"""
import datetime
import json
import os
import tempfile
import unittest
from unittest import mock

import workbench


class TestNormalizeState(unittest.TestCase):
    """_normalize_state：状态规范化与旧格式迁移。"""

    def test_empty_and_bad_data(self):
        # 空 / 非对象一律回到空状态，不让页面 500
        self.assertEqual(workbench._normalize_state({}),
                         {"current": "", "projects": {}})
        self.assertEqual(workbench._normalize_state([]),
                         {"current": "", "projects": {}})
        self.assertEqual(workbench._normalize_state("x"),
                         {"current": "", "projects": {}})

    def test_legacy_format_migrates_to_default(self):
        # 旧版单份 {"stages": {...}} 首次读取自动迁到「默认」课题
        legacy = {"stages": {"s1": True, "s2": False}, "saved_at": 123}
        out = workbench._normalize_state(legacy)
        self.assertEqual(out["current"], workbench._DEFAULT_PROJECT)
        self.assertIn(workbench._DEFAULT_PROJECT, out["projects"])
        self.assertEqual(out["projects"][workbench._DEFAULT_PROJECT]["stages"],
                         {"s1": True, "s2": False})

    def test_new_format_preserved(self):
        state = {"current": "A",
                 "projects": {"A": {"stages": {"s1": True}, "saved_at": 1}}}
        out = workbench._normalize_state(state)
        self.assertEqual(out["current"], "A")
        self.assertEqual(set(out["projects"]), {"A"})

    def test_bad_project_entry_skipped(self):
        # projects 里混入非 dict 的脏数据，跳过不崩
        state = {"current": "A", "projects": {"A": {"stages": {}}, "B": "bad"}}
        out = workbench._normalize_state(state)
        self.assertIn("A", out["projects"])
        self.assertNotIn("B", out["projects"])

    def test_current_fallback_when_missing(self):
        # current 指向不存在的课题时，回退到第一个课题
        state = {"current": "Ghost", "projects": {"B": {"stages": {}},
                                                 "A": {"stages": {}}}}
        out = workbench._normalize_state(state)
        self.assertEqual(out["current"], "A")


class TestCleanProject(unittest.TestCase):
    """_clean_project：课题名校验。"""

    def test_valid(self):
        self.assertEqual(workbench._clean_project("我的课题"), "我的课题")
        self.assertEqual(workbench._clean_project("a" * 40), "a" * 40)
        self.assertEqual(workbench._clean_project("  带空格  "), "带空格")

    def test_illegal(self):
        for bad in ("", ".", "..", "a/b", "a\\b", "a:b", "a?b", "a*b",
                    "a" * 41, "a\x00b"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                workbench._clean_project(bad)


class TestParseDigestText(unittest.TestCase):
    """_parse_digest_text：摘要文本解析（纯文本，无文件系统依赖）。"""

    SAMPLE = (
        "# 每日文献雷达 · 2026-12-07\n"
        "\n"
        "运行 12:00 ｜ 新增 3 篇\n"
        "\n"
        "- **论文甲** — [arXiv](https://arxiv.org/abs/0001.00001)\n"
        "  - 🅐 最强断言：某结论成立\n"
        "  - 🅑 量化证据：提升 12.3%\n"
        "- **论文乙** — [PMC](https://pmc.ncbi.nlm.nih.gov/123/)\n"
        "- **论文丙** — [EuropePMC](https://europepmc.org/article/X/Y)\n"
        "  - 🅐 最强断言：另一结论\n"
        "  - 🅑 量化证据：下降 4.5%\n"
    )

    def test_no_head(self):
        self.assertEqual(workbench._parse_digest_text("没有标题"),
                         {"date": None})

    def test_parse(self):
        out = workbench._parse_digest_text(self.SAMPLE)
        self.assertEqual(out["date"], "2026-12-07")
        self.assertEqual(out["run_at"], "12:00")
        self.assertEqual(out["new_count"], 3)
        # 论文乙没有断言行，不应进入 picks；只取有断言的
        self.assertEqual(len(out["picks"]), 2)
        self.assertEqual(out["picks"][0]["title"], "论文甲")
        self.assertEqual(out["picks"][0]["channel"], "arXiv")
        self.assertEqual(out["picks"][0]["claim"], "某结论成立")
        self.assertEqual(out["picks"][0]["numbers"], "提升 12.3%")

    def test_picks_capped_at_8(self):
        # 超过 8 条建议精读时截断
        lines = ["# 每日文献雷达 · 2026-12-07", "运行 12:00 ｜ 新增 20 篇", ""]
        for i in range(20):
            lines.append("- **P%d** — [x](https://e/%d)" % (i, i))
            lines.append("  - 🅐 最强断言：c%d" % i)
            lines.append("  - 🅑 量化证据：n%d" % i)
        out = workbench._parse_digest_text("\n".join(lines))
        self.assertEqual(len(out["picks"]), 8)


class TestConfigIssues(unittest.TestCase):
    """config_issues：配置一致性静态检查。"""

    def test_clean(self):
        cfg = {"stages": [{"id": "input"}],
               "tools": [{"id": "t1", "name": "T1", "stage": "input"}]}
        self.assertEqual(workbench.config_issues(cfg), [])

    def test_duplicate_id(self):
        cfg = {"stages": [{"id": "input"}],
               "tools": [{"id": "t1", "name": "A", "stage": "input"},
                        {"id": "t1", "name": "B", "stage": "input"}]}
        issues = workbench.config_issues(cfg)
        self.assertTrue(any("重复 id" in m for m in issues))

    def test_illegal_stage(self):
        cfg = {"stages": [{"id": "input"}],
               "tools": [{"id": "t1", "name": "A", "stage": "bogus"}]}
        issues = workbench.config_issues(cfg)
        self.assertTrue(any("非法 stage" in m for m in issues))

    def test_missing_id(self):
        cfg = {"stages": [{"id": "input"}],
               "tools": [{"name": "无id", "stage": "input"}]}
        issues = workbench.config_issues(cfg)
        self.assertTrue(any("缺 id" in m for m in issues))


class TestToolOk(unittest.TestCase):
    """tool_ok：路径与 url scheme 校验。"""

    def test_url_scheme_whitelist(self):
        self.assertTrue(workbench.tool_ok(
            {"kind": "url", "path": "https://wispaper.ai"}))
        self.assertTrue(workbench.tool_ok(
            {"kind": "url", "path": "http://data.rag.ac.cn"}))
        self.assertFalse(workbench.tool_ok(
            {"kind": "url", "path": "ftp://x.example"}))
        self.assertFalse(workbench.tool_ok(
            {"kind": "url", "path": "javascript:alert(1)"}))
        self.assertFalse(workbench.tool_ok(
            {"kind": "url", "path": "not-a-url"}))

    def test_file_path(self):
        self.assertFalse(workbench.tool_ok(
            {"kind": "file", "path": "D:/不存在的路径"}))
        # 用临时文件验证存在路径 + 指定 interpreter 的校验
        fd, path = tempfile.mkstemp()
        os.close(fd)
        try:
            self.assertTrue(workbench.tool_ok({"kind": "file", "path": path}))
            self.assertFalse(workbench.tool_ok(
                {"kind": "python_script", "path": path,
                 "interpreter": "D:/不存在的python"}))
        finally:
            os.remove(path)


class TestPipelineStateIO(unittest.TestCase):
    """save_pipeline_state / load_pipeline_state：用临时 state.json 隔离。"""

    def setUp(self):
        fd, self.tmp = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        self._old_state = workbench.STATE_PATH
        workbench.STATE_PATH = self.tmp
        # 清理可能残留的 .state-*.tmp（本机防护软件偶尔拖住句柄，
        # tearDown 的 os.remove 失败时下个 setUp 会撞到）
        d = os.path.dirname(self.tmp)
        for stale in [x for x in os.listdir(d) if x.startswith(".state-")]:
            try:
                os.remove(os.path.join(d, stale))
            except OSError:
                pass

    def tearDown(self):
        workbench.STATE_PATH = self._old_state
        try:
            os.remove(self.tmp)
        except OSError:
            pass   # 偶发被防护软件拖住，下个 setUp 会清理

    def test_roundtrip(self):
        saved = workbench.save_pipeline_state(
            {"s1": True, "s2": False}, project="课题A")
        self.assertEqual(saved["project"], "课题A")
        loaded = workbench.load_pipeline_state("课题A")
        self.assertEqual(loaded["stages"], {"s1": True, "s2": False})
        self.assertIn("课题A", loaded["projects"])

    def test_rejects_bad_stage_key(self):
        with self.assertRaises(ValueError):
            workbench.save_pipeline_state({"非法 键": True})

    def test_rejects_non_bool_value(self):
        with self.assertRaises(ValueError):
            workbench.save_pipeline_state({"s1": "yes"})

    def test_rejects_too_many_stages(self):
        too_many = {"k%d" % i: True for i in range(65)}
        with self.assertRaises(ValueError):
            workbench.save_pipeline_state(too_many)

    def test_atomic_write_leaves_valid_json(self):
        workbench.save_pipeline_state({"s1": True}, project="A")
        # 文件内容必须是合法 JSON，且不含残留临时文件
        with open(self.tmp, "r", encoding="utf-8") as f:
            data = json.load(f)
        self.assertIn("A", data["projects"])
        dir_files = os.listdir(os.path.dirname(self.tmp))
        self.assertFalse([x for x in dir_files if x.startswith(".state-")])

    def test_project_count_cap(self):
        # 填满上限后，再新建课题应被拒绝
        names = ["p%d" % i for i in range(workbench._MAX_PROJECTS)]
        for n in names:
            workbench.save_pipeline_state({"s": True}, project=n)
        with self.assertRaises(ValueError):
            workbench.save_pipeline_state({"s": True}, project="overflow")


class TestLoopbackOnly(unittest.TestCase):
    """main() 的环回绑定约束：对外暴露会让来源校验前提失效。

    Copilot 评审指出：do_POST 的 Origin/Host 校验依赖「服务绑在环回地址」，
    一旦配成 0.0.0.0，同网段页面可伪造 Host 头驱动启动。
    主进程拒绝非环回绑定，把前提在启动时钉死。
    """

    def _run_main(self, host):
        """跑 main() 并捕获首个 SystemExit 与 stdout；Server/serve_forever
        与端口探测全部 mock，保证真正起服务、也不因端口巧合被占用。"""
        cfg = {"meta": {"host": host, "port": 7787}, "tools": []}
        import io
        import contextlib
        buf = io.StringIO()
        server = mock.MagicMock()
        with mock.patch.object(workbench, "load_config", return_value=cfg), \
                mock.patch("sys.argv", ["workbench.py", "--no-browser"]), \
                mock.patch.object(workbench, "port_in_use", return_value=False), \
                mock.patch.object(workbench, "Server", return_value=server), \
                contextlib.redirect_stdout(buf):
            try:
                workbench.main()
            except SystemExit as e:
                return e.code, buf.getvalue(), server
        return None, buf.getvalue(), server

    def test_non_loopback_refused(self):
        for bad in ("0.0.0.0", "192.168.1.10", "10.0.0.5"):
            code, out, server = self._run_main(bad)
            self.assertEqual(code, 3)
            self.assertIn("拒绝启动", out)
            # 拒启发生在 Server 创建之前，不应尝试绑定
            self.assertFalse(server.serve_forever.called)

    def test_loopback_allowed(self):
        # 环回 host 越过拒启判断，进入正常启动路径（Server 被 mock）
        code, out, server = self._run_main("127.0.0.1")
        self.assertNotIn("拒绝启动", out)
        self.assertIsNone(code)   # 正常启动路径不 SystemExit
        self.assertTrue(server.serve_forever.called)


class TestOpsCommandCenter(unittest.TestCase):
    """2026-12-25 运行指挥台：空数据不崩、逾期顺延、动作白名单与路径白名单。"""

    def _empty_data_layer(self):
        return {"sqlite": {"available": False, "tables": {}, "size": 0},
                "meta_run": None, "filter_stats": {}, "source_stat": {}, "outcome": {},
                "review": {"total": 0, "applied": 0, "dedup": 0},
                "lock": {"present": False, "held": False, "age_hours": None, "since": ""},
                "error": ""}

    def test_snapshot_empty_state(self):
        with mock.patch.object(workbench, "_read_json_quiet", return_value=None), \
                mock.patch.object(workbench, "_ops_quarantine_cards", return_value=[]), \
                mock.patch.object(workbench, "_ops_data_layer", side_effect=self._empty_data_layer):
            snap = workbench.ops_snapshot({})
        self.assertEqual(snap["today"][0]["id"], "all_clear")
        self.assertEqual(snap["telemetry"]["history"], [])
        self.assertEqual(snap["quarantine"]["cards"], [])

    def test_snapshot_overdue_rollover(self):
        yesterday = (datetime.date.today() - datetime.timedelta(days=2)).isoformat() + "T12:00:00"
        states = {
            "pending_zotero.json": {"items": [{"title": "a"}]},
            "daily_watch_state.json": {
                "run_at": yesterday,
                "health": {"status": "unhealthy"},
                "search": {"status": "ok"},
                "eval": {"zotero": {"outage": True, "failed": 1, "queued": 1}},
            },
        }
        with mock.patch.object(workbench, "_read_json_quiet",
                               side_effect=lambda p, *a, **k: states.get(os.path.basename(p))), \
                mock.patch.object(workbench, "_ops_quarantine_cards", return_value=[]), \
                mock.patch.object(workbench, "_ops_data_layer", side_effect=self._empty_data_layer):
            snap = workbench.ops_snapshot({})
        ids = {i["id"] for i in snap["today"]}
        self.assertIn("pending_zotero", ids)
        self.assertIn("daily_watch", ids)
        dw = next(i for i in snap["today"] if i["id"] == "daily_watch")
        self.assertTrue(dw["overdue"])
        self.assertEqual(dw["severity"], "danger")
        self.assertIn("已顺延 2 天", dw["detail"])

    def test_action_whitelist(self):
        self.assertFalse(workbench.ops_action({"action": "drop_database"})["ok"])

    def test_review_path_traversal_rejected(self):
        for bad in ("../../evil.md", "C:/Windows/win.ini", "../2026/foo.md"):
            res = workbench.ops_action({"action": "review", "card_id": bad,
                                        "decision": "move_back"})
            self.assertFalse(res["ok"], bad)

    def test_review_dry_run_default(self):
        with mock.patch.object(workbench, "_ops_audit") as aud, \
                mock.patch("pathlib.Path.is_file", return_value=True), \
                mock.patch("quality_gate.review_decision", return_value={"title": "t", "applied": False}) as rd:
            res = workbench.ops_action({"action": "review", "card_id": "2026-12-24/test.md",
                                        "decision": "move_back"})
        self.assertTrue(res["ok"])
        rd.assert_called_once()
        self.assertFalse(rd.call_args.kwargs["apply"])
        aud.assert_called_once()

    def test_flush_pending_empty_queue(self):
        with mock.patch.object(workbench, "_read_json_quiet", return_value={"items": []}), \
                mock.patch.object(workbench.subprocess, "run") as run:
            res = workbench.ops_action({"action": "flush_pending"})
        self.assertTrue(res["ok"])
        self.assertIn("队列为空", res["message"])
        run.assert_not_called()

    def test_inventory_summary_parses_kpi(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "全任务成果清单.html").write_text(
                '<div class="kpi"><div class="n">442</div><div class="l">文献总数（去重后）</div></div>'
                '<div class="kpi"><div class="n">188</div><div class="l">带 PDF 全文</div></div>'
                '<div class="kpi"><div class="n">254</div><div class="l">仅元数据（无 PDF）</div></div>'
                '<div class="kpi"><div class="n">6</div><div class="l">覆盖主题方向</div></div>'
                '<div class="note">本次检出 3 组「同标题不同 DOI」条目</div>', encoding="utf-8")
            with mock.patch.object(workbench._wp, "DEST_ROOT", Path(td)):
                inv = workbench._ops_inventory_summary()
        self.assertEqual(inv["total"], 442)
        self.assertEqual(inv["pdf"], 188)
        self.assertEqual(inv["meta_only"], 254)
        self.assertEqual(inv["directions"], 6)
        self.assertEqual(inv["same_title_multi_doi"], 3)

    def test_import_and_reset_backup_state(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            sp = root / "state.json"
            sp.write_text(json.dumps({"current": "默认", "projects": {
                "默认": {"stages": {"s1": True}, "saved_at": 1}}}), encoding="utf-8")
            with mock.patch.object(workbench, "STATE_PATH", str(sp)), \
                    mock.patch.object(workbench._wp, "STATE_DIR", root), \
                    mock.patch.object(workbench, "_ops_audit"):
                bad = workbench.ops_action({"action": "import_state", "state": {
                    "projects": {"X": {"stages": {"s1": "yes"}}}}})
                self.assertFalse(bad["ok"])
                self.assertEqual(json.loads(sp.read_text(encoding="utf-8"))["projects"]["默认"]["stages"]["s1"], True)
                ok = workbench.ops_action({"action": "import_state", "state": {
                    "current": "课题A", "projects": {"课题A": {"stages": {"s1": True, "s2": False}}}}})
                self.assertTrue(ok["ok"])
                self.assertTrue(ok["backup"])
                self.assertEqual(json.loads(sp.read_text(encoding="utf-8"))["projects"]["课题A"]["stages"]["s1"], True)
                rst = workbench.ops_action({"action": "reset_stages", "project": "课题A"})
                self.assertTrue(rst["ok"])
                self.assertEqual(json.loads(sp.read_text(encoding="utf-8"))["projects"]["课题A"]["stages"], {})
                self.assertEqual(len(list(root.glob("state_backup_*.json"))), 2)

    def test_data_layer_sqlite_and_meta(self):
        import sqlite3
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            conn = sqlite3.connect(str(root / "harvest.sqlite3"))
            for t in ("runs", "papers", "downloads", "oa_hits", "quarantine", "source_calls"):
                conn.execute('CREATE TABLE "%s" (id INTEGER)' % t)
            conn.execute("INSERT INTO runs VALUES (1)")
            conn.execute("INSERT INTO papers VALUES (1)")
            conn.commit()
            conn.close()
            (root / "search_meta.json").write_text(json.dumps({"runs": [{
                "run_id": "T1", "filter_stats": {"raw": 100, "after_cap": 5},
                "source_stat": {"openalex": 60}, "outcome": {"fresh": 5}}]}), encoding="utf-8")
            (root / "quarantine_review.jsonl").write_text(
                json.dumps({"applied": True, "dedup": "d"}) + "\n", encoding="utf-8")
            with mock.patch.object(workbench._wp, "STATE_DIR", root):
                dl = workbench._ops_data_layer()
        self.assertEqual(dl["error"], "")
        self.assertTrue(dl["sqlite"]["available"])
        self.assertEqual(dl["sqlite"]["tables"]["papers"], 1)
        self.assertEqual(dl["sqlite"]["tables"]["runs"], 1)
        self.assertEqual(dl["filter_stats"]["raw"], 100)
        self.assertEqual(dl["outcome"]["fresh"], 5)
        self.assertEqual(dl["review"], {"total": 1, "applied": 1, "dedup": 1})
        self.assertFalse(dl["lock"]["present"])

    def test_data_layer_missing_db_no_stale_lock_alarm(self):
        import time
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            lock = root / "daily_watch.lock"
            lock.write_text("", encoding="utf-8")
            old = time.time() - 4 * 3600
            os.utime(lock, (old, old))
            with mock.patch.object(workbench._wp, "STATE_DIR", root):
                dl = workbench._ops_data_layer()
                items = workbench._ops_today_items({"pending": {}, "daily_watch": {},
                    "health_full": None, "health_quick": None, "metrics": [],
                    "eval_metrics": [], "proposals": {}, "cards": [], "data_layer": dl})
        self.assertIn("尚未生成", dl["error"])
        self.assertTrue(dl["lock"]["present"])
        self.assertFalse(dl["lock"]["held"])
        ids = [it["id"] for it in items]
        self.assertIn("data_layer", ids)
        self.assertNotIn("watch_lock", ids)

    def test_data_layer_corrupt_sqlite_tolerated(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "harvest.sqlite3").write_bytes(b"not a sqlite file")
            with mock.patch.object(workbench._wp, "STATE_DIR", root):
                dl = workbench._ops_data_layer()
        self.assertIn("损坏", dl["error"])
        self.assertFalse(dl["sqlite"]["available"])

    def test_lock_probe_held_vs_free_without_truncating(self):
        from pathlib import Path
        try:
            import msvcrt
        except ImportError:
            self.skipTest("仅 Windows msvcrt 文件锁")
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "daily_watch.lock"
            p.write_bytes(b"keep")
            free = workbench._ops_lock_probe(p)
            self.assertTrue(free["present"])
            self.assertFalse(free["held"])
            self.assertEqual(p.read_bytes(), b"keep")
            with open(p, "r+b") as fh:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                held = workbench._ops_lock_probe(p)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            self.assertTrue(held["held"])
            self.assertEqual(p.read_bytes(), b"keep")

    def test_snapshot_old_lock_file_no_false_alarm(self):
        dl = self._empty_data_layer()
        dl["lock"] = {"present": True, "held": False, "age_hours": 8.0, "since": "2026-12-26 11:00"}
        with mock.patch.object(workbench, "_read_json_quiet", return_value=None), \
                mock.patch.object(workbench, "_ops_quarantine_cards", return_value=[]), \
                mock.patch.object(workbench, "_ops_data_layer", return_value=dl):
            snap = workbench.ops_snapshot({})
        self.assertEqual(snap["today"][0]["id"], "all_clear")
        dl["lock"]["held"] = True
        with mock.patch.object(workbench, "_read_json_quiet", return_value=None), \
                mock.patch.object(workbench, "_ops_quarantine_cards", return_value=[]), \
                mock.patch.object(workbench, "_ops_data_layer", return_value=dl):
            snap = workbench.ops_snapshot({})
        self.assertIn("watch_running", [i["id"] for i in snap["today"]])

    def test_audit_rotation_keeps_one_generation(self):
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "workbench_ops.jsonl"
            p.write_text("x" * (workbench._OPS_AUDIT_MAX + 10), encoding="utf-8")
            with mock.patch.object(workbench, "_OPS_AUDIT", str(p)):
                workbench._ops_audit("review", {"ok": True})
            self.assertTrue((Path(td) / "workbench_ops.jsonl.1").is_file())
            lines = p.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 1)
            self.assertEqual(json.loads(lines[0])["action"], "review")


if __name__ == "__main__":
    unittest.main(verbosity=2)
