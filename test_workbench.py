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


if __name__ == "__main__":
    unittest.main(verbosity=2)
