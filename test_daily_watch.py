# -*- coding: utf-8 -*-
"""
科研工作台 · daily_watch 单元测试

设计原则：
- 只用标准库 unittest + unittest.mock，不引入第三方依赖；
- 所有外部依赖（subprocess / Ollama / Zotero MCP / paper_eval / paper_fetch）
  全部 mock，不触发真实检索、评估、入库，不依赖本机路径；
- 重点覆盖两处健壮性加固：
  1) _mcp_call：mcp_call.py 返回非 JSON 时退避重试，不冒泡中断入库链路；
  2) _eval_and_report：eval_batch 抛异常时兜底为空结果，日报仍能落盘。

运行：
    python -m unittest test_daily_watch -v
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import daily_watch


def _mcp_ok(text):
    """构造一个 MCP 成功响应（result.content[0].text = text）。"""
    return {"result": {"content": [{"text": text}]}}


class TestParsePapersFromFile(unittest.TestCase):
    """_parse_papers_from_file：从 firebridge 写的 markdown 反解候选。"""

    def _write(self, text):
        fd, path = tempfile.mkstemp(suffix=".md")
        os.close(fd)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        self.addCleanup(os.remove, path)
        return Path(path)

    def test_basic(self):
        text = ("# 查询: 益生菌\n"
                "## 论文甲\n- **来源**: doi:10.1/a\n- **作者**: A\n"
                "- **日期**: 2024\n摘要甲\n"
                "## 论文乙\n- **来源**: pmid:123\n摘要乙\n")
        papers = daily_watch._parse_papers_from_file(self._write(text))
        self.assertEqual(len(papers), 2)
        self.assertEqual(papers[0]["title"], "论文甲")
        self.assertEqual(papers[0]["_query"], "益生菌")
        self.assertEqual(papers[0]["source"], "doi:10.1/a")
        self.assertEqual(papers[1]["_query"], "益生菌")
        self.assertEqual(papers[1]["abstract"], "摘要乙")

    def test_no_sections(self):
        # 没有 '# 查询' 分节 → 空列表
        self.assertEqual(daily_watch._parse_papers_from_file(
            self._write("随便内容\n")), [])


class TestSourceToIdentifier(unittest.TestCase):
    """_source_to_identifier：来源 → Zotero 标识（DOI/PMID/pmcid 反查）。"""

    def test_direct(self):
        self.assertEqual(daily_watch._source_to_identifier("doi:10.1/x"),
                         "doi:10.1/x")
        self.assertEqual(daily_watch._source_to_identifier("pmid:123"),
                         "pmid:123")

    def test_pmcid_reverse_lookup(self):
        # pmcid 经 EBI 反查 DOI；mock paper_fetch._get
        fake_fetch = mock.Mock()
        fake_fetch._get.return_value = json.dumps(
            {"resultList": {"result": [{"doi": "10.2/y"}]}})
        with mock.patch.dict(sys.modules, {"paper_fetch": fake_fetch}):
            self.assertEqual(daily_watch._source_to_identifier("pmcid:PMC123"),
                             "doi:10.2/y")

    def test_pmcid_no_doi(self):
        fake_fetch = mock.Mock()
        fake_fetch._get.return_value = json.dumps(
            {"resultList": {"result": []}})
        with mock.patch.dict(sys.modules, {"paper_fetch": fake_fetch}):
            self.assertIsNone(daily_watch._source_to_identifier("pmcid:PMC123"))

    def test_other_source(self):
        # arxiv 等不支持的格式 → None（该篇跳过 Zotero）
        self.assertIsNone(daily_watch._source_to_identifier("arxiv:123.4567"))


class TestMcpCall(unittest.TestCase):
    """_mcp_call：核心加固——非 JSON 响应的退避重试。"""

    def test_normal(self):
        fake = mock.Mock(returncode=0, stdout=json.dumps({"r": 2}), stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake):
            self.assertEqual(daily_watch._mcp_call("x", {}, retries=0),
                             {"r": 2})

    def test_rc_nonzero_raises(self):
        fake = mock.Mock(returncode=1, stdout="", stderr="boom")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.time.sleep"):
            with self.assertRaises(RuntimeError):
                daily_watch._mcp_call("x", {}, retries=0)

    def test_non_json_retries_then_raises(self):
        # returncode=0 但 stdout 非 JSON（mcp_call.py 偶发行为）→
        # 兜底重试，重试耗尽抛 RuntimeError，不冒 ValueError
        fake = mock.Mock(returncode=0, stdout="Traceback (most recent call last)",
                         stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.time.sleep"):
            with self.assertRaises(RuntimeError) as ctx:
                daily_watch._mcp_call("x", {}, retries=1)
            self.assertIn("非 JSON", str(ctx.exception))

    def test_non_json_then_success(self):
        # 第一次非 JSON，第二次正常 → 返回 dict
        fake_bad = mock.Mock(returncode=0, stdout="not json", stderr="")
        fake_ok = mock.Mock(returncode=0, stdout=json.dumps({"a": 1}), stderr="")
        with mock.patch("daily_watch.subprocess.run",
                        side_effect=[fake_bad, fake_ok]), \
             mock.patch("daily_watch.time.sleep"):
            self.assertEqual(daily_watch._mcp_call("x", {}, retries=1),
                             {"a": 1})


class TestHealthCheck(unittest.TestCase):
    """health_check：汇总行解析与异常兜底。"""

    def test_healthy(self):
        fake = mock.Mock(returncode=0,
                         stdout="结果: 43/43 可用\n其余行", stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.log"):
            r = daily_watch.health_check()
            self.assertEqual(r["status"], "healthy")
            self.assertEqual(r["ok"], 43)
            self.assertEqual(r["total"], 43)

    def test_degraded(self):
        fake = mock.Mock(returncode=0,
                         stdout="结果: 40/43 可用\n", stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.log"):
            r = daily_watch.health_check()
            self.assertEqual(r["status"], "degraded")
            self.assertEqual(r["ok"], 40)

    def test_timeout_is_error(self):
        with mock.patch("daily_watch.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("cmd", 180)), \
             mock.patch("daily_watch.log"):
            r = daily_watch.health_check()
            self.assertEqual(r["status"], "error")


class TestRunFirebridge(unittest.TestCase):
    """run_firebridge：解析「已写入」行 + 批次容错。"""

    def test_no_keywords(self):
        with mock.patch("daily_watch.log"):
            self.assertEqual(daily_watch.run_firebridge([], 4)["status"],
                             "skipped")

    def test_parses_written_file(self):
        # 模拟 firebridge 输出「已写入 <md>」，反解出候选
        fd, md = tempfile.mkstemp(suffix=".md")
        os.close(fd)
        with open(md, "w", encoding="utf-8") as f:
            f.write("# 查询: 益生菌\n## 论文甲\n- **来源**: doi:10.1/a\n摘要\n")
        self.addCleanup(os.remove, md)
        fake = mock.Mock(returncode=0, stdout=f"已写入 {md}\n", stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "VENV_PY") as vpy:
            vpy.is_file.return_value = True
            r = daily_watch.run_firebridge(["益生菌"], 4,
                                           from_date="2023-01-01")
            self.assertEqual(r["status"], "ok")
            self.assertEqual(r["candidates"], 1)
            self.assertEqual(r["batches_ok"], 1)

    def test_batch_failure_does_not_crash(self):
        # 批次返回非零 rc → 记录失败，继续，整体 status=error
        fake = mock.Mock(returncode=2, stdout="", stderr="limit hit")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "VENV_PY") as vpy:
            vpy.is_file.return_value = True
            r = daily_watch.run_firebridge(["kw1"], 4)
            self.assertEqual(r["status"], "error")
            self.assertEqual(r["batches_ok"], 0)


class TestZoteroAdd(unittest.TestCase):
    """_zotero_add：前置去重 + 入库状态判定。"""

    def _mcp_side(self, name, args, retries=1):
        if name == "get_libraries":
            return _mcp_ok("[]")
        if name == "get_collection_items":
            # 分类内已有 DOI 10.1/abc
            return _mcp_ok(json.dumps([{"DOI": "10.1/ABC"}]))
        if name == "get_subcollections":
            return _mcp_ok("[]")
        if name == "create_collection":
            return _mcp_ok(json.dumps({"key": "NEWKEY"}))
        if name == "add_by_identifier":
            return _mcp_ok(json.dumps({"data": {"results": [
                {"status": "imported", "item": {"itemKey": "ITEM1"}}]}}))
        if name == "write_note":
            return _mcp_ok("{}")
        return {}

    def test_dedup_and_add(self):
        papers = [
            {"title": "已存在", "source": "doi:10.1/abc",
             "judgment": {"verdict": "keep"}},
            {"title": "新论文", "source": "doi:10.2/new",
             "judgment": {"verdict": "keep"}},
        ]
        fd, fake_mcp = tempfile.mkstemp(suffix=".py")
        os.close(fd)
        self.addCleanup(os.remove, fake_mcp)
        mcp = mock.Mock(side_effect=self._mcp_side)
        with mock.patch.object(daily_watch, "_ZOTERO_MCP_CALL",
                               Path(fake_mcp)), \
             mock.patch("daily_watch._zotero_running", return_value=True), \
             mock.patch("daily_watch._mcp_call", mcp), \
             mock.patch("daily_watch.log"):
            r = daily_watch._zotero_add(
                papers, collection_key="6EJMDI2M", note_only_top=3)
            # 去重命中（已在库）计 ok（不重复入库），新论文入库也计 ok
            self.assertEqual(r["ok"], 2)
            self.assertEqual(r["skipped"], 0)
            # 去重生效：add_by_identifier 只对新论文调用一次，已存在的不再调
            add_calls = [c for c in mcp.call_args_list
                         if c.args and c.args[0] == "add_by_identifier"]
            self.assertEqual(len(add_calls), 1)

    def test_no_identifier_skipped(self):
        papers = [{"title": "无标识", "source": "arxiv:123",
                   "judgment": {"verdict": "keep"}}]
        fd, fake_mcp = tempfile.mkstemp(suffix=".py")
        os.close(fd)
        self.addCleanup(os.remove, fake_mcp)
        with mock.patch.object(daily_watch, "_ZOTERO_MCP_CALL",
                               Path(fake_mcp)), \
             mock.patch("daily_watch._zotero_running", return_value=True), \
             mock.patch("daily_watch._mcp_call",
                        side_effect=self._mcp_side), \
             mock.patch("daily_watch.log"):
            r = daily_watch._zotero_add(papers, note_only_top=3)
            self.assertEqual(r["skipped"], 1)
            self.assertEqual(r["ok"], 0)


class TestIngest(unittest.TestCase):
    """_ingest：Ollama 离线时先拉起，避免 00:24 那场空"✗ ingest 失败"。"""

    def test_ollama_offline_skips_ingest(self):
        # ingest.py 首行就查 Ollama，离线直接 return 1，日志只剩空失败——
        # _ingest 先调 _ensure_ollama，拉不起就跳过并写清原因
        with mock.patch("daily_watch._ensure_ollama", return_value=False), \
             mock.patch("daily_watch.log") as log, \
             mock.patch("daily_watch.subprocess.run") as run:
            res = daily_watch._ingest()
        self.assertFalse(res)
        run.assert_not_called()   # 不执行 ingest.py，省一次空跑
        msgs = [c.args[0] for c in log.call_args_list]
        self.assertIn("  ✗ Ollama 离线，ingest 跳过（候选已落 inbox，可手动 lit ingest）",
                      msgs)

    def test_ollama_online_runs_ingest(self):
        with mock.patch("daily_watch._ensure_ollama", return_value=True), \
             mock.patch("daily_watch.log"):
            fake = mock.Mock(returncode=0, stdout="完成：12 篇入库\n", stderr="")
            with mock.patch("daily_watch.subprocess.run", return_value=fake):
                res = daily_watch._ingest()
        self.assertTrue(res)


class TestEvalAndReport(unittest.TestCase):
    """_eval_and_report：核心加固——eval_batch 失败时日报仍落盘。"""

    def setUp(self):
        self.tmp_report = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: _rmtree(self.tmp_report))

    def _patched(self, mock_eval, mock_fetch):
        return [
            mock.patch.dict(sys.modules,
                            {"paper_eval": mock_eval,
                             "paper_fetch": mock_fetch}),
            mock.patch("daily_watch._ensure_ollama", return_value=True),
            mock.patch("daily_watch._zotero_add",
                       return_value={"ok": 0, "failed": 0,
                                     "skipped": 0, "notes": 0}),
            mock.patch("daily_watch.log"),
            mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report),
        ]

    def test_eval_batch_failure_still_writes_report(self):
        # eval_batch 抛异常 → 兜底为空结果，日报仍写
        mock_eval = mock.Mock()
        mock_eval.eval_batch.side_effect = Exception("ollama boom")
        mock_eval.pick_top.return_value = []
        mock_fetch = mock.Mock()
        with self._patched(mock_eval, mock_fetch)[0], \
             self._patched(mock_eval, mock_fetch)[1], \
             self._patched(mock_eval, mock_fetch)[2], \
             self._patched(mock_eval, mock_fetch)[3], \
             self._patched(mock_eval, mock_fetch)[4]:
            res = daily_watch._eval_and_report(
                [{"title": "P", "source": "doi:10.1/x"}], top_limit=3)
            self.assertEqual(res["candidates"], 0)
            self.assertEqual(res["top"], [])
            files = list(self.tmp_report.glob("daily_watch_*.md"))
            self.assertEqual(len(files), 1, "评估失败时日报仍应落盘")

    def test_empty_candidates_skipped(self):
        mock_eval = mock.Mock()
        mock_fetch = mock.Mock()
        with mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report):
            res = daily_watch._eval_and_report([], top_limit=3)
            self.assertEqual(res["status"], "skipped")
            self.assertEqual(res["candidates"], 0)
            # 空候选也落盘：让"今天没捞到"有记录，而不是静默无产出
            files = list(self.tmp_report.glob("daily_watch_*.md"))
            self.assertEqual(len(files), 1)

    def test_empty_candidates_report_says_no_candidates(self):
        # 日报正文要区分"没捞到"和"捞到但全 skip"，方便人一眼定位瓶颈
        with mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report):
            daily_watch._eval_and_report([], top_limit=3)
        text = (self.tmp_report / sorted(
            self.tmp_report.glob("daily_watch_*.md"))[0]).read_text(
            encoding="utf-8")
        self.assertIn("今日无候选——检索未捞到文献。", text)

    def test_paper_eval_import_failure_still_writes_report(self):
        # paper_eval 模块不存在/损坏 → 日报仍写，status=error 而非崩掉
        with mock.patch.dict(sys.modules, {"paper_eval": None}), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report):
            res = daily_watch._eval_and_report(
                [{"title": "P", "source": "doi:10.1/x"}], top_limit=3)
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["candidates"], 1)
        self.assertEqual(res["top"], [])
        self.assertEqual(len(list(self.tmp_report.glob("daily_watch_*.md"))), 1)

    def test_ollama_offline_still_writes_report(self):
        # Ollama 拉不起来 → 跳过评估，日报仍写
        with mock.patch("daily_watch._ensure_ollama", return_value=False), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report):
            res = daily_watch._eval_and_report(
                [{"title": "P", "source": "doi:10.1/x"}], top_limit=3)
        self.assertEqual(res["status"], "ollama_offline")
        self.assertEqual(len(list(self.tmp_report.glob("daily_watch_*.md"))), 1)

    def test_pick_top_failure_still_writes_report(self):
        # 精选环节异常 → 空 top，日报仍写
        mock_eval = mock.Mock()
        mock_eval.eval_batch.return_value = [
            {"title": "K", "source": "doi:10.1/k",
             "judgment": {"verdict": "keep", "novelty": "n",
                          "evidence": "e", "detractor": "d", "why": "w"}}]
        mock_eval.pick_top.side_effect = Exception("pick boom")
        mock_fetch = mock.Mock()
        with mock.patch.dict(sys.modules,
                             {"paper_eval": mock_eval,
                              "paper_fetch": mock_fetch}), \
             mock.patch("daily_watch._ensure_ollama", return_value=True), \
             mock.patch("daily_watch._zotero_add",
                        return_value={"ok": 0, "failed": 0,
                                      "skipped": 0, "notes": 0}), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report):
            res = daily_watch._eval_and_report(
                [{"title": "K", "source": "doi:10.1/k"}], top_limit=3)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["top"], [])
        self.assertEqual(len(list(self.tmp_report.glob("daily_watch_*.md"))), 1)

    def test_zotero_add_failure_still_writes_report(self):
        # Zotero 入库异常 → 日志记录，日报仍写
        mock_eval = mock.Mock()
        mock_eval.eval_batch.return_value = [
            {"title": "K", "source": "doi:10.1/k",
             "judgment": {"verdict": "keep", "novelty": "n",
                          "evidence": "e", "detractor": "d", "why": "w"}}]
        mock_eval.pick_top.return_value = []
        mock_fetch = mock.Mock()
        with mock.patch.dict(sys.modules,
                             {"paper_eval": mock_eval,
                              "paper_fetch": mock_fetch}), \
             mock.patch("daily_watch._ensure_ollama", return_value=True), \
             mock.patch("daily_watch._zotero_add",
                        side_effect=Exception("zotero boom")), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report):
            res = daily_watch._eval_and_report(
                [{"title": "K", "source": "doi:10.1/k"}], top_limit=3)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["zotero"]["failed"], 0)
        self.assertEqual(len(list(self.tmp_report.glob("daily_watch_*.md"))), 1)

    def test_normal_flow(self):
        # 正常评估 → keep/skip 统计 + 日报
        mock_eval = mock.Mock()
        mock_eval.eval_batch.return_value = [
            {"title": "K", "source": "doi:10.1/k",
             "judgment": {"verdict": "keep", "novelty": "n",
                          "evidence": "e", "detractor": "d", "why": "w",
                          "elapsed_s": 25}},
            {"title": "S", "source": "doi:10.1/s",
             "judgment": {"verdict": "skip", "novelty": "n",
                          "evidence": "e", "detractor": "d", "why": "w",
                          "elapsed_s": 25}},
        ]
        mock_eval.pick_top.return_value = [
            {"title": "K", "source": "doi:10.1/k",
             "judgment": {"verdict": "keep", "novelty": "n",
                          "evidence": "e", "detractor": "d", "why": "w",
                          "elapsed_s": 25}}]
        mock_fetch = mock.Mock()
        mock_fetch.fetch_fulltext.return_value = {
            "ok": False, "error": "skip"}
        p = self._patched(mock_eval, mock_fetch)
        with p[0], p[1], p[2], p[3], p[4]:
            res = daily_watch._eval_and_report(
                [{"title": "K", "source": "doi:10.1/k"},
                 {"title": "S", "source": "doi:10.1/s"}], top_limit=3)
            self.assertEqual(res["status"], "ok")
            self.assertEqual(res["keeps"], 1)
            self.assertEqual(res["skips"], 1)
            self.assertEqual(len(res["top"]), 1)
            files = list(self.tmp_report.glob("daily_watch_*.md"))
            self.assertEqual(len(files), 1)


def _rmtree(path: Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
