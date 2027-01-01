# -*- coding: utf-8 -*-
"""辅助脚本的回归测试（workbench_paths / migrate_zotero / link_check / dep_health）。

这些模块此前没有被任何测试 import。只测纯函数与「不产生外部副作用」的性质：
网络调用、子进程、文件写入全部落到临时目录或 mock，不触网、不起进程。
"""
import contextlib
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import daily_watch
import dep_health
import dw_lib
import link_check
import migrate_zotero as mz
import workbench_paths as wp


class TestDwLib(unittest.TestCase):
    """R5 拆分第一步：纯函数外移到 dw_lib，daily_watch 原名回导。"""

    IO_MODULES = {"subprocess", "socket", "urllib", "requests", "httpx", "sqlite3", "shutil"}

    def test_daily_watch_reexports_dw_lib_objects(self):
        for name in vars(dw_lib):
            if name.startswith("_") and not name.startswith("__") or name.isupper():
                self.assertIs(getattr(daily_watch, name), getattr(dw_lib, name), name)

    def test_dw_lib_imports_no_io_and_has_no_runtime_paths(self):
        import ast
        tree = ast.parse(Path(dw_lib.__file__).read_text(encoding="utf-8"))
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom) and node.module:
                mods.add(node.module.split(".")[0])
        self.assertFalse(mods & self.IO_MODULES, mods & self.IO_MODULES)
        # 按名字引用判定（文档字符串里提到这些名字不算依赖）
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        self.assertFalse(names & {"STATE_DIR", "LOG_DIR", "REPORT_DIR", "log",
                                  "_mcp_call", "LOCK_FILE", "PENDING_ZOTERO"},
                         names & {"STATE_DIR", "LOG_DIR", "REPORT_DIR", "log",
                                  "_mcp_call", "LOCK_FILE", "PENDING_ZOTERO"})


class TestWorkbenchPaths(unittest.TestCase):
    def test_module_level_paths_are_resolved(self):
        # 本机 config.json 存在时，关键路径必须解析成绝对路径而不是落回 "."
        if wp.load_config().get("meta", {}).get("bases"):
            for p in (wp.WORKBENCH, wp.STATE_DIR):
                self.assertTrue(p.is_absolute(), str(p))
                self.assertNotEqual(p.name, ".")
        self.assertEqual(wp.CONFIG_JSON, wp.WORKBENCH / "config.json")
        self.assertEqual(wp.STATE_DIR, wp.WORKBENCH / "tasks_state")

    def test_load_config_tolerates_missing_or_broken_file(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(wp, "BASE", Path(d)):
                self.assertEqual(wp.load_config(), {}, "缺文件返回空 dict")
                (Path(d) / "config.json").write_text("{not json", encoding="utf-8")
                self.assertEqual(wp.load_config(), {}, "坏 JSON 返回空 dict")

    def test_bases_falls_back_to_empty_when_unresolvable(self):
        with mock.patch.object(wp.paths, "resolve_config", side_effect=KeyError("meta")):
            self.assertEqual(wp.bases(), {})


class TestMigrateZotero(unittest.TestCase):
    """migrate_zotero：只复制不动原件，重跑幂等，源缺失跳过。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="mz_test_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.src_dir = self.tmp / "zotero_storage"
        self.src_dir.mkdir()
        self.dest = self.tmp / "dest"
        (self.src_dir / "a.pdf").write_bytes(b"%PDF-1.4 " + b"x" * 50)
        inv = [
            {"title": "<i>Chlorella</i>  growth &amp; lipid", "year": "2024",
             "topics": ["小球藻与微藻"], "authors": ["Zhang S", "Li W", "Wang L", "Extra"],
             "doi": "10.1/a", "abstract": "<p>Abstract<br>text</p>", "collections": ["P1", "雷达"],
             "file": str(self.src_dir / "a.pdf")},
            {"title": "Missing source", "year": "", "topics": [], "file": str(self.src_dir / "gone.pdf")},
        ]
        self.inventory = self.tmp / "inv.json"
        self.inventory.write_text(json.dumps(inv, ensure_ascii=False), encoding="utf-8")
        for p in (mock.patch.object(mz, "INVENTORY", self.inventory),
                  mock.patch.object(mz, "DEST_ROOT", self.dest),
                  mock.patch.object(mz, "LOG", self.tmp / "migrate.log")):
            p.start()
            self.addCleanup(p.stop)

    def test_clean_strips_html_and_unescapes(self):
        self.assertEqual(mz.clean("<i>Chlorella</i>  growth &amp; lipid"), "Chlorella growth & lipid")
        self.assertEqual(mz.clean(None), "")
        # 回归：块级标签两侧的词不得粘在一起
        self.assertEqual(mz.clean("Abstract<br>text"), "Abstract text")
        self.assertEqual(mz.clean("<p>Result</p><p>Discussion</p>"), "Result Discussion")
        self.assertEqual(mz.clean("IL-6<sup>+</sup>"), "IL-6+", "行内标签仍原样拼接")

    def test_safe_replaces_windows_illegal_chars(self):
        s = mz.safe('a<b>c:d/e\\f|g?h*"i')
        for ch in '<>:"/\\|?*':
            self.assertNotIn(ch, s)
        self.assertEqual(mz.safe(""), "untitled")
        self.assertEqual(len(mz.safe("x" * 500)), 100)

    def test_main_copies_then_is_idempotent_and_never_touches_source(self):
        src = self.src_dir / "a.pdf"
        src_bytes = src.read_bytes()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            mz.main()
            first = out.getvalue()
        pdfs = list(self.dest.rglob("*.pdf"))
        self.assertEqual(len(pdfs), 1, "源缺失的那篇跳过，只复制存在的")
        self.assertEqual(pdfs[0].parent.relative_to(self.dest).as_posix(), "小球藻与微藻/2024")
        self.assertTrue(pdfs[0].name.startswith("2024_Chlorella"), pdfs[0].name)
        card = pdfs[0].with_suffix(".md")
        txt = card.read_text(encoding="utf-8")
        self.assertIn("- 主题方向：小球藻与微藻", txt)
        self.assertIn("Zhang S, Li W, Wang L", txt)
        self.assertNotIn("Extra", txt, "作者最多列 3 位")
        self.assertIn("Abstract text", txt, "摘要里的 HTML 标签应被去掉")
        self.assertIn("源文件不存在", first)
        self.assertEqual(src.read_bytes(), src_bytes, "原 Zotero 附件不得被改动")

        with contextlib.redirect_stdout(io.StringIO()) as out:
            mz.main()
        self.assertIn("复制 0 篇，跳过（已存在）1 篇", out.getvalue(), "重跑不得重复复制")
        self.assertEqual(len(list(self.dest.rglob("*.pdf"))), 1)


class TestLinkCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lc_test_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        (self.tmp / "c.md").write_text(
            "# T\n\n## 下载链接\n\n- [PDF](https://doi.org/10.1000/x)\n"
            "- [原文](https://example.org/landing)\n- [local](local.pdf)\n"
            "- [mirror](https://example.org/mirror.pdf)\n\n## 摘要\n"
            "- [notalink](https://doi.org/10.1000/y)\n", encoding="utf-8")
        (self.tmp / "nolinks.md").write_text("# T\n", encoding="utf-8")
        (self.tmp / "定时任务优化方案.html").write_text("", encoding="utf-8")
        p = mock.patch.object(link_check, "ROOT", self.tmp)
        p.start()
        self.addCleanup(p.stop)

    def test_collect_only_download_section_external_links(self):
        got = link_check.collect_external_links()
        urls = [(g["label"], g["url"]) for g in got]
        # 只收 doi.org / PMC / PubMed / 标注「原文」的链接
        self.assertIn(("PDF", "https://doi.org/10.1000/x"), urls)
        self.assertIn(("原文", "https://example.org/landing"), urls)
        self.assertEqual(len(got), 2, "不收本地链接、普通镜像直链、其他小节里的链接")

    def test_probe_classification(self):
        cases = [
            (mock.MagicMock(status=200), None, "ok"),
            (mock.MagicMock(status=503), None, "unknown"),
        ]
        for resp, _unused_err, want in cases:
            cm = mock.MagicMock()
            cm.__enter__.return_value = resp
            with mock.patch.object(link_check.urllib.request, "urlopen", return_value=cm):
                self.assertEqual(link_check.probe("https://example.org/x"), want)
        for code, want in ((403, "unknown"), (429, "unknown"), (404, "dead"), (500, "dead")):
            err = urllib.error.HTTPError("u", code, "m", {}, None)
            try:
                with mock.patch.object(link_check.urllib.request, "urlopen", side_effect=err):
                    self.assertEqual(link_check.probe("https://example.org/x"), want, code)
            finally:
                err.close()
        with mock.patch.object(link_check.urllib.request, "urlopen", side_effect=OSError("x")):
            self.assertEqual(link_check.probe("https://example.org/x"), "unknown")


class TestDepHealth(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dh_test_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        for p in (mock.patch.object(dep_health, "LOG_DIR", self.tmp),
                  mock.patch.object(dep_health, "STATE_DIR", self.tmp),
                  mock.patch.object(dep_health, "MCP_CALL", self.tmp / "mcp_call.py"),
                  mock.patch.object(dep_health, "PY", self.tmp / "python.exe")):
            p.start()
            self.addCleanup(p.stop)

    def test_probe_mcp_skips_when_bridge_missing(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(dep_health.probe_mcp(), "down")

    def test_probe_mcp_judges_by_jsonrpc_not_by_keywords(self):
        (self.tmp / "mcp_call.py").write_text("", encoding="utf-8")
        (self.tmp / "python.exe").write_text("", encoding="utf-8")
        # 标题里含 "error" 字样不该被误判为 down
        ok_payload = json.dumps({"jsonrpc": "2.0", "result": {"libraries": [
            {"name": "Trial error analysis in oncology"}]}})
        proc = mock.Mock(returncode=0, stdout=ok_payload, stderr="")
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(dep_health.subprocess, "run", return_value=proc), \
                mock.patch.object(dep_health, "_zotero_running", return_value=True):
            self.assertEqual(dep_health.probe_mcp(), "ok")

    def test_probe_mcp_skips_when_zotero_not_running(self):
        # 2027-01-01：Zotero 进程不在运行 → 短路返回 down，并记录「未启动」明细
        (self.tmp / "mcp_call.py").write_text("", encoding="utf-8")
        (self.tmp / "python.exe").write_text("", encoding="utf-8")
        called = []
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(dep_health, "_zotero_running", return_value=False), \
                mock.patch.object(dep_health.subprocess, "run",
                                  side_effect=lambda *a, **k: called.append(a) or mock.Mock()):
            self.assertEqual(dep_health.probe_mcp(), "down")
        self.assertEqual(called, [])  # 没有发起 MCP 子进程调用
        self.assertIn("未启动", dep_health.MCP_DETAIL.get("Zotero-MCP", ""))

    def test_probe_mcp_down_on_traceback(self):
        (self.tmp / "mcp_call.py").write_text("", encoding="utf-8")
        (self.tmp / "python.exe").write_text("", encoding="utf-8")
        proc = mock.Mock(returncode=0, stdout="", stderr="Traceback (most recent call last): ...")
        with contextlib.redirect_stdout(io.StringIO()), \
                mock.patch.object(dep_health.subprocess, "run", return_value=proc), \
                mock.patch.object(dep_health, "_zotero_running", return_value=True):
            self.assertEqual(dep_health.probe_mcp(), "down")

    def test_probe_api_rate_limit_is_not_an_outage(self):
        err = urllib.error.HTTPError("https://api.openalex.org/works?x=1", 429, "m", {}, None)
        try:
            with mock.patch.object(dep_health.urllib.request, "urlopen", side_effect=err):
                self.assertEqual(dep_health.probe_api("https://api.openalex.org/works?x=1"), "rate_limited")
        finally:
            err.close()


class TestRefreshInventory(unittest.TestCase):
    """refresh_inventory：任务归属表与下载链接构造（决定清单里每篇论文挂哪些入口）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ri_test_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        import refresh_inventory as ri
        self.ri = ri
        state = self.tmp / "state"
        state.mkdir()
        (state / "harvest_state_2026-12-13.json").write_text(json.dumps({"papers": [
            {"doi": "10.1/A", "title": "Alpha Paper"}]}), encoding="utf-8")
        (state / "harvest_state_2026-12-19.json").write_text(json.dumps(
            {"base_date": "2026-12-19", "papers": [{"doi": "10.1/a", "title": "Earlier Title"}]}),
            encoding="utf-8")
        # 无日期快照不在 TASK_LABELS 里，也不匹配 harvest_state_*.json，不应被读入
        (state / "harvest_state.json").write_text(json.dumps({"papers": [
            {"doi": "10.9/ignored", "title": "Ignored"}]}), encoding="utf-8")
        (self.tmp / "x").mkdir()
        for p in (mock.patch.object(ri, "STATE_DIR", state),
                  mock.patch.object(ri, "ROOT", self.tmp)):
            p.start()
            self.addCleanup(p.stop)

    def test_load_task_map_normalises_keys_and_fixed_label_wins(self):
        m = self.ri.load_task_map()
        self.assertEqual(m["10.1/a"], "补跑·12-19", "DOI 归一为小写；同篇出现在多批时标较晚一批")
        self.assertEqual(m["alpha paper"], "补跑·12-13", "只在一批里出现的用该批标签")
        self.assertEqual(m["earlier title"], "补跑·12-19")
        self.assertNotIn("10.9/ignored", m)
        self.assertIsNone(m.get("nonexistent"))

    def test_build_download_links_prefers_local(self):
        md = self.tmp / "x" / "2026 paper.md"
        got = self.ri.build_download_links(md, "10.1/A.", "", "PMC123", "https://pub.example/x",
                                           True, True)
        self.assertEqual([l for l, _ in got][:2], ["本地PDF", "全文文本"], "本地 PDF / 全文优先")
        self.assertTrue(got[0][1].startswith("./x/"))
        self.assertIn("https://doi.org/10.1/A", [u for _, u in got], "DOI 去掉结尾句点")

    def test_build_download_links_external_fallbacks(self):
        md = self.tmp / "y.md"
        got = self.ri.build_download_links(md, "", "12345", "", "", False)
        self.assertEqual(got, [("PubMed", "https://pubmed.ncbi.nlm.nih.gov/12345/")])
        got = self.ri.build_download_links(md, "", "", "", "https://pub.example/x", False)
        self.assertEqual(got, [("原文", "https://pub.example/x")])
        got = self.ri.build_download_links(md, "", "", "PMC9", "", False)
        self.assertEqual([l for l, _ in got], ["PMC全文"], "已有 PMC 全文时不再挂「原文」")

    def test_build_download_links_rejects_card_outside_root(self):
        # has_pdf 时卡片必须位于 ROOT 内：清单里的相对路径才有意义
        with self.assertRaises(ValueError):
            self.ri.build_download_links(Path(self.tmp.parent / "elsewhere" / "a.md"), "", "", "", "", True)


def _tree(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in Path(root).rglob("*") if p.is_file()}


class TestExportPendingOps(unittest.TestCase):
    """export_pending_ops：只读导出待办清单。import 与 build() 都不得写任何文件。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="epo_test_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        lib = self.lib = self.tmp / "lib"
        iso = lib / "_隔离待核"
        for d in ("2026-01-01", "2026-01-02"):
            (iso / d).mkdir(parents=True)
        card = "# T\n- 标题：%s\n- 主题方向：%s\n- 年份：%s\n- DOI：10.1/x\n"
        (iso / "2026-01-01" / "2026-01-01 pass.md").write_text(card % ("Pass <Paper>", "", "2026"), encoding="utf-8")
        (iso / "2026-01-02" / "2026-01-01 pass.md").write_text(card % ("Pass <Paper>", "", "2026"), encoding="utf-8")
        (iso / "2026-01-01" / "2026-01-01 off.md").write_text(card % ("Off Topic", "", "2026"), encoding="utf-8")
        (lib / "2026" / "生物制药").mkdir(parents=True)
        (lib / "2026" / "生物制药" / "2026 nopdf.md").write_text(card % ("No Pdf Here", "", "2026"), encoding="utf-8")
        (lib / "2026" / "2027_bad.md").write_text(card % ("Bad Year", "生物学", "2027"), encoding="utf-8")
        (lib / "待办_旧清单.md").write_text(card % ("Ignored", "", "2026"), encoding="utf-8")
        (lib / "2026" / "生物制药" / "2026 withpdf.pdf").write_bytes(b"%PDF")
        (lib / "2026" / "生物制药" / "2026 withpdf.md").write_text(card % ("Has Pdf", "生物学", "2026"), encoding="utf-8")
        self.review = self.tmp / "review.json"
        self.review.write_text(json.dumps([
            {"file": "2026-01-01 pass.md", "new": "通过"},
            {"file": "2026-01-01 off.md", "new": "明确跑题"},
        ]), encoding="utf-8")

    def test_import_has_no_side_effects(self):
        import importlib
        snapshot = _tree(self.tmp)
        importlib.reload(__import__("export_pending_ops"))
        self.assertEqual(_tree(self.tmp), snapshot)

    def test_build_is_read_only_and_counts_are_right(self):
        import export_pending_ops as epo
        snapshot = _tree(self.tmp)
        text, stats = epo.build(self.lib, self.review)
        self.assertEqual(_tree(self.tmp), snapshot, "build() 不得写任何文件")
        # no_topic：主题方向为空的 4 张（pass×2 / off / nopdf）——空字段不得把下一行误读成方向
        # no_pdf：正文目录里没有同名 PDF 的 2 张（nopdf / 2027_bad）；withpdf 旁边有 PDF 不计
        self.assertEqual(stats, {"cards": 6, "move_back": 1, "merge_iso": 3, "iso_dup": 1,
                                 "no_topic": 4, "no_pdf": 2, "offtopic": 1, "bad_year": 1})
        # rel 走 str(relative_to)，Windows 是反斜杠、Linux 是斜杠，比对前统一成分隔符无关形式
        topics = {c["rel"].replace("\\", "/"): c["topic"] for c in epo.scan_cards(self.lib)}
        self.assertEqual(topics["2026/生物制药/2026 nopdf.md"], "", "空字段读出来必须是空串")
        self.assertIn("Pass &lt;Paper&gt;", text, "标题里的 HTML 必须转义")
        self.assertNotIn("Pass <Paper>", text)
        self.assertNotIn("Ignored", text, "待办_ 前缀的旧清单不当作卡片")

    def test_each_table_restarts_numbering_at_one(self):
        import export_pending_ops as epo
        text, _ = epo.build(self.lib, self.review)
        for heading in ("① 移回正库", "② 合并隔离区", "③ 补齐方向字段", "④ 修正全文标记"):
            i = text.index(heading)
            first_row = text.index("<tr><td>", i)
            self.assertEqual(text[first_row:first_row + 14], "<tr><td>1</td>", heading + " 应从 1 开始编号")

    def test_missing_review_file_is_tolerated(self):
        import export_pending_ops as epo
        text, stats = epo.build(self.lib, self.tmp / "nope.json")
        self.assertEqual((stats["move_back"], stats["offtopic"]), (0, 0))
        self.assertIn("（无）", text)

    def test_main_writes_only_the_report(self):
        import export_pending_ops as epo
        out = self.tmp / "out" / "report.html"
        before = set(_tree(self.tmp))
        with contextlib.redirect_stdout(io.StringIO()) as stdout:
            rc = epo.main(["--lib", str(self.lib), "--review", str(self.review), "--out", str(out)])
        self.assertEqual(rc, 0)
        self.assertTrue(out.is_file())
        self.assertEqual(set(_tree(self.tmp)) - before, {str(out.relative_to(self.tmp))}, "只新增报告一个文件")
        self.assertIn("①移回 1", stdout.getvalue())
