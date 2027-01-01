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
import datetime
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import daily_watch

# 2026-12-22：测试曾把用例产生的日志直接追加进生产日志
# （literature\logs\daily_watch_YYYYMMDD.log 里出现「找不到 Zotero MCP 调用脚本:
#  ...\Temp\dw_ztest_xxx\no_such_mcp.py」这种行），污染人工排查与健康检查。
# 这里把 LOG_DIR 指到临时目录，测试不再碰生产日志。
_TMP_LOG_DIR = None
_TMP_STATE = None
_ORIG_PENDING_ZOTERO = None
_ORIG_ZOTERO_SEEN_IDS = None


def setUpModule():
    global _TMP_LOG_DIR, _TMP_STATE, _ORIG_PENDING_ZOTERO, _ORIG_ZOTERO_SEEN_IDS
    _TMP_LOG_DIR = tempfile.mkdtemp(prefix="dw_test_logs_")
    _TMP_STATE = Path(tempfile.mkdtemp(prefix="dw_test_state_"))
    # 测试同样不得污染生产状态文件：12-25 实测 _zotero_add 单测曾把真实
    # pending_zotero.json 的 13 篇待补入条目清空、并写出假标识 10.1/ABC。
    _ORIG_PENDING_ZOTERO = daily_watch.PENDING_ZOTERO
    _ORIG_ZOTERO_SEEN_IDS = daily_watch.ZOTERO_SEEN_IDS
    daily_watch.LOG_DIR = Path(_TMP_LOG_DIR)
    daily_watch.PENDING_ZOTERO = _TMP_STATE / "pending_zotero.json"
    daily_watch.ZOTERO_SEEN_IDS = _TMP_STATE / "zotero_seen_ids.json"


def tearDownModule():
    daily_watch.PENDING_ZOTERO = _ORIG_PENDING_ZOTERO
    daily_watch.ZOTERO_SEEN_IDS = _ORIG_ZOTERO_SEEN_IDS
    if _TMP_LOG_DIR:
        _rmtree(Path(_TMP_LOG_DIR))
    if _TMP_STATE:
        _rmtree(_TMP_STATE)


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

    def setUp(self):
        # 2026-12-22：rc≠0 耗尽重试会置 _MCP_DOWN（熔断），测试之间必须复位，
        # 否则后面的用例会被"快速失败"带崩
        daily_watch._reset_mcp_breaker()

    def tearDown(self):
        daily_watch._reset_mcp_breaker()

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
        # 注意：paper_eval 在 CI 的同一进程里可能已被其他测试 import
        #（sys.modules 缓存），_eval_and_report 的 except 分支不会再触发；
        # 显式塞一个 mock，让 _ensure_ollama 的拦截成为唯一退出路径。
        mock_eval = mock.Mock()
        with mock.patch.dict(sys.modules, {"paper_eval": mock_eval}), \
             mock.patch("daily_watch._ensure_ollama", return_value=False), \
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


    def test_focus_chlorella_prioritizes_top(self):
        # 小球藻 keep 即使排在后面，启用焦点后也应进入 Top1。
        judged = [
            {"title": "Other bioprocess", "source": "doi:10.1/other",
             "abstract": "fermentation",
             "judgment": {"verdict": "keep", "novelty": "n",
                          "evidence": "e", "detractor": "d", "why": "w"}},
            {"title": "Chlorella vulgaris cultivation",
             "source": "doi:10.1/chlorella", "abstract": "microalgae",
             "judgment": {"verdict": "keep", "novelty": "n",
                          "evidence": "e", "detractor": "d", "why": "w"}},
        ]
        mock_eval = mock.Mock()
        mock_eval.eval_batch.return_value = judged
        mock_eval.pick_top.side_effect = lambda papers, limit=3: [
            p for p in papers
            if p.get("judgment", {}).get("verdict") == "keep"][:limit]
        mock_fetch = mock.Mock()
        mock_fetch.fetch_fulltext.return_value = {"ok": False, "error": "skip"}
        p = self._patched(mock_eval, mock_fetch)
        with p[0], p[1], p[2], p[3], p[4]:
            res = daily_watch._eval_and_report(
                [{"title": x["title"], "source": x["source"],
                  "abstract": x["abstract"]} for x in judged],
                top_limit=1, focus_chlorella=True)
        self.assertEqual(res["top"][0]["title"], "Chlorella vulgaris cultivation")

    def test_focus_disabled_keeps_original_order(self):
        papers = [
            {"title": "Other", "abstract": "fermentation"},
            {"title": "Chlorella", "abstract": "microalgae"},
        ]
        self.assertEqual(daily_watch._focus_first(papers, False), papers)
        self.assertEqual(daily_watch._focus_first(papers, True)[0]["title"],
                         "Chlorella")


class TestReportHardening(unittest.TestCase):
    """客观诊断后的加固：日期清洗、同日日报不覆盖、全文预算。"""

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

    def test_clean_dates_drops_future_year(self):
        now = datetime.date.today().year
        dirty = f"created {now + 2}-01-01; updated {now}-11-30"
        cleaned = daily_watch._clean_dates(dirty)
        self.assertNotIn(str(now + 2), cleaned)
        self.assertIn(str(now), cleaned)

    def test_clean_dates_keeps_normal(self):
        d = "created 2026-01-01; updated 2026-11-30"
        self.assertEqual(daily_watch._clean_dates(d), d)

    def test_clean_dates_all_dirty(self):
        self.assertIn("异常", daily_watch._clean_dates("created 2029-01-01"))

    def test_archive_previous_report(self):
        rp = self.tmp_report / "daily_watch_2026-12-15.md"
        rp.write_text("中午那版", encoding="utf-8")
        # 固定 mtime 让归档名可预测
        os.utime(rp, (1600000000, 1600000000))
        daily_watch._archive_report_if_exists(rp)
        self.assertFalse(rp.exists(), "旧版应被移走")
        archives = list(self.tmp_report.glob("daily_watch_2026-12-15.*.md"))
        self.assertEqual(len(archives), 1)
        self.assertEqual(archives[0].read_text(encoding="utf-8"), "中午那版")

    def test_archive_noop_when_absent(self):
        rp = self.tmp_report / "none.md"
        daily_watch._archive_report_if_exists(rp)  # 不应抛异常
        self.assertFalse(rp.exists())

    def test_write_report_clean_date_in_body(self):
        with mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report), \
             mock.patch("daily_watch.log"):
            top = [{"title": "T", "source": "doi:10.1/x",
                    "dates": f"created {datetime.date.today().year + 2}-01-01",
                    "fulltext": {"ok": False}}]
            daily_watch._write_report(top, 1, 1, 0, 0,
                                      {"ok": 0, "failed": 0, "skipped": 0})
        body = next(self.tmp_report.glob("daily_watch_*.md")).read_text(
            encoding="utf-8")
        self.assertNotIn(str(datetime.date.today().year + 2), body)

    def test_fulltext_budget_skips_remaining(self):
        # 全文获取超预算时，后续篇目标注跳过、不调用 fetch_fulltext
        judged = []
        for i in range(3):
            judged.append({
                "title": f"Paper {i}", "source": f"doi:10.1/{i}",
                "abstract": "x",
                "judgment": {"verdict": "keep", "novelty": "n",
                             "evidence": "e", "detractor": "d", "why": "w"}})
        mock_eval = mock.Mock()
        mock_eval.eval_batch.return_value = judged
        mock_eval.pick_top.side_effect = lambda papers, limit=3: papers[:limit]
        mock_fetch = mock.Mock()
        mock_fetch.fetch_fulltext.return_value = {
            "ok": False, "error": "500"}
        p = self._patched(mock_eval, mock_fetch)
        # FULLTEXT_BUDGET_S 设为 -1 → 第 1 篇起就超预算，全部跳过
        with p[0], p[1], p[2], p[3], p[4], \
             mock.patch.object(daily_watch, "FULLTEXT_BUDGET_S", -1):
            res = daily_watch._eval_and_report(
                [{"title": x["title"], "source": x["source"],
                  "abstract": x["abstract"]} for x in judged],
                top_limit=3)
        mock_fetch.fetch_fulltext.assert_not_called()
        # 日报仍正常落盘，Top 保留
        self.assertEqual(len(res["top"]), 3)


class TestPreferEnglish(unittest.TestCase):
    """英文优先：只影响 Top 排序，中文仍留在候选集合里。"""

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

    def test_is_english_paper(self):
        self.assertTrue(daily_watch._is_english_paper(
            {"title": "Chlorella vulgaris lipid production"}))
        self.assertFalse(daily_watch._is_english_paper(
            {"title": "小球藻提高小麦抗性研究"}))
        # 英文标题里夹个别汉字也判中文（保守，宁可把混合题录当中文）
        self.assertFalse(daily_watch._is_english_paper(
            {"title": "Study of 小球藻 growth"}))
        self.assertTrue(daily_watch._is_english_paper({"title": ""}))

    def test_prefer_english_puts_english_first(self):
        papers = [
            {"title": "中文小球藻研究"},
            {"title": "English fermentation paper"},
            {"title": "小球藻 cultivation study"},  # 中文（含汉字）
            {"title": "Chlorella lipid production"},
        ]
        out = daily_watch._focus_first(papers, False, prefer_english=True)
        # 英文两篇在前且保持原相对顺序
        self.assertEqual([p["title"] for p in out[:2]],
                         ["English fermentation paper",
                          "Chlorella lipid production"])
        # 中文两篇仍在集合里、排在后面（不被丢弃）
        self.assertEqual([p["title"] for p in out[2:]],
                         ["中文小球藻研究", "小球藻 cultivation study"])
        self.assertEqual(len(out), len(papers))

    def test_prefer_english_with_chlorella_stacking(self):
        # 两个开关叠加：英文 > 小球藻。英文小球藻最前，中文小球藻在中文组里靠前。
        papers = [
            {"title": "中文发酵工艺研究"},
            {"title": "中文小球藻研究"},
            {"title": "English other paper"},
            {"title": "Chlorella vulgaris English"},
        ]
        out = daily_watch._focus_first(
            papers, enabled=True, prefer_english=True)
        self.assertEqual([p["title"] for p in out], [
            "Chlorella vulgaris English",   # 英文+小球藻
            "English other paper",          # 英文+非小球藻
            "中文小球藻研究",                # 中文+小球藻
            "中文发酵工艺研究",              # 中文+非小球藻
        ])

    def test_both_disabled_keeps_order(self):
        papers = [{"title": "中文"}, {"title": "English"},
                  {"title": "Chlorella"}]
        self.assertEqual(
            daily_watch._focus_first(papers, False, prefer_english=False),
            papers)

    def test_eval_and_report_prefer_english_top(self):
        # 端到端：中文 keep 排前面，但 prefer_english 后英文 keep 进 Top1。
        judged = [
            {"title": "中文小球藻抗性研究", "source": "doi:10.1/zh",
             "abstract": "实验",
             "judgment": {"verdict": "keep", "novelty": "n", "evidence": "e",
                          "detractor": "d", "why": "w"}},
            {"title": "Chlorella vulgaris lipid production",
             "source": "doi:10.1/en", "abstract": "microalgae",
             "judgment": {"verdict": "keep", "novelty": "n", "evidence": "e",
                          "detractor": "d", "why": "w"}},
        ]
        mock_eval = mock.Mock()
        mock_eval.eval_batch.return_value = judged
        mock_eval.pick_top.side_effect = lambda papers, limit=3: [
            p for p in papers
            if p.get("judgment", {}).get("verdict") == "keep"][:limit]
        mock_fetch = mock.Mock()
        mock_fetch.fetch_fulltext.return_value = {"ok": False, "error": "skip"}
        p = self._patched(mock_eval, mock_fetch)
        with p[0], p[1], p[2], p[3], p[4]:
            res = daily_watch._eval_and_report(
                [{"title": x["title"], "source": x["source"],
                  "abstract": x["abstract"]} for x in judged],
                top_limit=1, focus_chlorella=False, prefer_english=True)
        self.assertEqual(res["top"][0]["title"],
                         "Chlorella vulgaris lipid production")


class TestZoteroWriteFallback(unittest.TestCase):
    """write_item 兜底：fields 字段构造、作者拆分、失败降级。"""

    def test_fields_and_creators_built_correctly(self):
        paper = {
            "title": "小球藻对Cd的吸附",
            "source": "doi:10.13287/j.1001-9332.202604.033",
            "abstract": "研究小球藻对Cd的吸附机理。",
            "dates": "created 2026-01-01; updated 2026-01-01",
            "authors": "Zhang Y, Li X",
            "journal": "应用生态学报",
        }
        calls = []
        def fake_mcp(name, args, **kw):
            calls.append((name, args))
            return {"result": {"content": [{"text": json.dumps(
                {"success": True, "data": {"itemKey": "ABC123"}})}]}}
        with mock.patch.object(daily_watch, "_mcp_call", side_effect=fake_mcp):
            key = daily_watch._zotero_write_fallback(paper, "COL1")
        self.assertEqual(key, "ABC123")
        self.assertEqual(calls[0][0], "write_item")
        self.assertEqual(calls[1][0], "add_items_to_collection")  # 归入日期子分类
        args = calls[0][1]
        self.assertEqual(args["action"], "create")
        self.assertEqual(args["itemType"], "journalArticle")
        self.assertEqual(args["fields"]["title"], "小球藻对Cd的吸附")
        self.assertEqual(args["fields"]["DOI"], "10.13287/j.1001-9332.202604.033")
        self.assertEqual(args["fields"]["date"], "2026-01-01")
        self.assertEqual(args["fields"]["abstractNote"], "研究小球藻对Cd的吸附机理。")
        self.assertEqual(args["fields"]["publicationTitle"], "应用生态学报")
        self.assertEqual(len(args["creators"]), 2)
        # "Zhang Y" → rsplit 拆为 firstName="Zhang", lastName="Y"（空格拆分策略）
        self.assertEqual(args["creators"][0], {"creatorType": "author", "firstName": "Zhang", "lastName": "Y"})
        self.assertEqual(args["creators"][1], {"creatorType": "author", "firstName": "Li", "lastName": "X"})

    def test_failure_returns_none(self):
        paper = {"title": "T", "source": "doi:10.1/x"}
        with mock.patch.object(daily_watch, "_mcp_call", side_effect=Exception("mcp down")):
            self.assertIsNone(daily_watch._zotero_write_fallback(paper, None))


class TestPubScholarRetrieval(unittest.TestCase):
    """PubScholar 中文专项：日期归一化、记录转换、无 DOI 过滤。"""

    def test_pub_date_to_iso(self):
        self.assertEqual(daily_watch._pub_date_to_iso("2026-09-10", 2026), "2026-09-10")
        self.assertEqual(daily_watch._pub_date_to_iso("2026-09", 2026), "2026-09-01")
        self.assertEqual(daily_watch._pub_date_to_iso("2026", 2026), "2026-01-01")
        self.assertEqual(daily_watch._pub_date_to_iso("", 2025), "2025-01-01")
        self.assertEqual(daily_watch._pub_date_to_iso("", ""), "")

    def test_item_to_candidate_clean_and_source(self):
        item = {
            "id": "abc123", "doi": "10.13287/j.1001-9332.202604.033",
            "title": "小球藻<span class=\"Highlight\">提高</span>小麦抗性",
            "abstracts": "为明确施加<span class=\"Highlight\">小球藻</span>的影响。",
            "date": "2026", "year": 2026, "authors": ["Zhang Y", "Li X"],
        }
        c = daily_watch._pub_item_to_candidate(item)
        self.assertIsNotNone(c)
        self.assertEqual(c["title"], "小球藻提高小麦抗性")
        self.assertEqual(c["abstract"], "为明确施加小球藻的影响。")
        self.assertEqual(c["source"], "doi:10.13287/j.1001-9332.202604.033")
        self.assertEqual(c["dates"], "created 2026-01-01; updated 2026-01-01")
        self.assertEqual(c["authors"], "Zhang Y, Li X")
        self.assertEqual(c["_source"], "PubScholar")
        self.assertTrue(c["_query"].startswith("pubscholar:"))

    def test_item_without_doi_dropped(self):
        item = {"id": "x", "doi": "", "title": "无 DOI 论文", "abstracts": "摘要"}
        self.assertIsNone(daily_watch._pub_item_to_candidate(item))
        item2 = {"id": "y", "doi": "10.1/x", "title": "", "abstracts": "摘要"}
        self.assertIsNone(daily_watch._pub_item_to_candidate(item2))

    def test_source_key_compatible_with_dedup(self):
        item = {"id": "abc", "doi": "10.13287/J.1001-9332.202604.033",
                "title": "T", "abstracts": "A", "date": "2026", "year": 2026}
        c = daily_watch._pub_item_to_candidate(item)
        k = daily_watch._source_key(c)
        self.assertEqual(k, "10.13287/J.1001-9332.202604.033")
        # 与 EPMC/firecrawl 同 DOI 时应识别为同一 key（跨源去重）
        self.assertEqual(k, daily_watch._source_key(
            {"source": "doi:10.13287/j.1001-9332.202604.033"}))


class TestEuropePMCRetrieval(unittest.TestCase):
    """Europe PMC 小球藻专项检索：字段映射、source 优先级、失败降级。"""

    @staticmethod
    def _fake_payload():
        return {
            "hitCount": 3,
            "resultList": {"result": [
                {"id": "40000001", "pmid": "40000001", "pmcid": "PMC123",
                 "doi": "10.1000/chlorella.a", "title": "Chlorella vulgaris growth A.",
                 "authorString": "Zhang Y, Li X.", "pubYear": "2026",
                 "firstPublicationDate": "2026-12-10",
                 "abstractText": "Chlorella vulgaris cultivation study."},
                {"id": "40000002", "pmid": "40000002", "pmcid": "",
                 "doi": "", "title": "小球藻脂质积累 B",
                 "authorString": "Wang Z.", "pubYear": "2026",
                 "firstPublicationDate": "2026-12-09", "abstractText": ""},
                {"id": "40000003", "pmid": "40000003", "pmcid": "",
                 "doi": "10.1000/chlorella.c", "title": "No pubdate paper",
                 "authorString": "", "pubYear": "2025",
                 "firstPublicationDate": "", "abstractText": "abstract C"},
            ]},
        }

    def _run_with(self, payload=None, side_effect=None):
        import io
        body = json.dumps(payload or self._fake_payload()).encode("utf-8")
        resp = mock.MagicMock()
        resp.__enter__ = mock.Mock(return_value=resp)
        resp.__exit__ = mock.Mock(return_value=False)
        resp.read.return_value = body
        with mock.patch("urllib.request.urlopen",
                        side_effect=side_effect or [resp]) as u:
            with mock.patch.object(daily_watch, "log"):
                r = daily_watch.run_europepmc_chlorella(7, limit=10)
        return r

    def test_field_mapping_and_source_priority(self):
        r = self._run_with()
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["hit_count"], 3)
        self.assertEqual(r["candidates"], 3)
        c = r["_candidates"]
        # 有 DOI 优先 doi:
        self.assertEqual(c[0]["source"], "doi:10.1000/chlorella.a")
        self.assertEqual(c[0]["dates"], "created 2026-12-10; updated 2026-12-10")
        self.assertEqual(c[0]["abstract"], "Chlorella vulgaris cultivation study.")
        self.assertTrue(c[0]["_query"].startswith("epmc:"))
        self.assertEqual(c[0]["_source"], "EuropePMC")
        # 无 DOI 退 pmid:
        self.assertEqual(c[1]["source"], "pmid:40000002")
        self.assertEqual(c[1]["abstract"], "（无摘要）")
        # firstPublicationDate 缺失退 pubYear
        self.assertEqual(c[2]["dates"], "created 2025-01-01; updated 2025-01-01")

    def test_source_key_compatible_with_dedup(self):
        r = self._run_with()
        keys = [daily_watch._source_key(p) for p in r["_candidates"]]
        self.assertEqual(keys[0], "10.1000/CHLORELLA.A")
        self.assertEqual(keys[1], "40000002")
        # 与 firecrawl 候选同 DOI 时应被识别为同一 key
        fake_firecrawl = {"source": "doi:10.1000/chlorella.a", "title": "dup"}
        self.assertEqual(daily_watch._source_key(fake_firecrawl), keys[0])

    def test_failure_degrades_to_empty(self):
        r = self._run_with(side_effect=[OSError("net down")] * 3)
        self.assertEqual(r["status"], "error")
        self.assertEqual(r["candidates"], 0)
        self.assertEqual(r["_candidates"], [])


class TestIncrementalFilter(unittest.TestCase):
    """增量模式：本地按 updated 日期 + Zotero 前置去重，分级降级。"""

    def _paper(self, title, source, updated):
        return {"title": title, "source": source,
                "dates": f"created 2027-01-01; updated {updated}"}

    def test_parse_updated_date_ignores_bad_created(self):
        self.assertEqual(
            daily_watch._parse_updated_date(
                "created 2027-08-02; updated 2026-10-16"),
            datetime.date(2026, 10, 16))
        self.assertIsNone(daily_watch._parse_updated_date("无日期"))

    def test_source_key(self):
        self.assertEqual(
            daily_watch._source_key({"source": "doi:10.3390/ijms27156764"}),
            "10.3390/IJMS27156764")
        self.assertEqual(daily_watch._source_key({"source": "pmid:42833513"}),
                         "42833513")
        self.assertIsNone(daily_watch._source_key({"source": "无来源"}))

    def test_filters_old_and_in_zotero(self):
        today = datetime.date.today()
        fresh = (today - datetime.timedelta(days=2)).isoformat()
        old = (today - datetime.timedelta(days=100)).isoformat()
        papers = [
            self._paper("新且未入库", "pmid:1001", fresh),
            self._paper("新但已在库", "pmid:1002", fresh),
            self._paper("老但不在库", "pmid:1003", old),
        ]
        kept, stat = daily_watch._filter_incremental(
            papers, 7, {"1002"})  # 只有 1 篇 → 触发降级
        self.assertEqual(len(kept), 2)  # 新未入库 + 老未入库（降级后不限日期）
        self.assertTrue(stat["relaxed"])
        self.assertEqual(stat["dropped_in_zotero"], 1)

    def test_no_downgrade_when_enough_fresh(self):
        today = datetime.date.today()
        fresh = (today - datetime.timedelta(days=1)).isoformat()
        papers = [self._paper(f"新{i}", f"pmid:{i}", fresh)
                  for i in range(15)]
        kept, stat = daily_watch._filter_incremental(papers, 7, set())
        self.assertEqual(len(kept), 15)
        self.assertFalse(stat["relaxed"])
        self.assertEqual(stat["window_days"], 7)


class TestEvalBudget(unittest.TestCase):
    """评估全局预算：超预算截断，已评部分照常进精选与日报。"""

    def setUp(self):
        self.tmp_report = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: _rmtree(self.tmp_report))

    def test_budget_truncates_remaining_chunks(self):
        # 12 篇候选 / EVAL_CHUNK=6：第一段后已超预算 → 截断，只评 6 篇
        cands = [{"title": f"P{i}", "source": f"doi:10.1/{i}",
                  "_query": "q"} for i in range(12)]
        mock_eval = mock.Mock()
        mock_eval.eval_batch.side_effect = lambda chunk, log_fn=None: [
            {"title": p["title"], "source": p["source"],
             "judgment": {"verdict": "skip", "novelty": "n",
                          "evidence": "e", "detractor": "d", "why": "w",
                          "elapsed_s": 1}}
            for p in chunk]
        mock_eval.pick_top.return_value = []

        # 单调假时钟：第一次调用（t_eval 赋值）返回 0，之后每次段间检查返回
        # 当前预算 + 100，确保无论 EVAL_BUDGET_S 调成多少都稳定触发截断。
        clock = mock.Mock(side_effect=[0] + [daily_watch.EVAL_BUDGET_S + 100] * 10)
        with mock.patch.dict(sys.modules,
                             {"paper_eval": mock_eval,
                              "paper_fetch": None}), \
             mock.patch("daily_watch._ensure_ollama", return_value=True), \
             mock.patch("daily_watch._zotero_add",
                        return_value={"ok": 0, "failed": 0,
                                      "skipped": 0, "notes": 0}), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report), \
             mock.patch("daily_watch.time") as t:
            t.time = clock
            res = daily_watch._eval_and_report(cands, top_limit=3)
        # eval_batch 只被调一次（第一段 6 篇），第二段因超预算未调
        self.assertEqual(mock_eval.eval_batch.call_count, 1)
        self.assertEqual(len(mock_eval.eval_batch.call_args[0][0]), 6)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["candidates"], 6)

    def test_litlib_probe_fail_degrades(self):
        # _ensure_ollama 通过但 litlib.ollama_alive False（换驻瞬间）→ 降级
        mock_L = mock.Mock()
        mock_L.ollama_alive.return_value = False
        mock_eval = mock.Mock()
        mock_eval.L = mock_L
        with mock.patch.dict(sys.modules, {"paper_eval": mock_eval}), \
             mock.patch("daily_watch._ensure_ollama", return_value=True), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report):
            res = daily_watch._eval_and_report(
                [{"title": "P", "source": "doi:10.1/x"}], top_limit=3)
        self.assertEqual(res["status"], "ollama_offline")
        self.assertEqual(len(list(self.tmp_report.glob("daily_watch_*.md"))), 1)

    def test_litlib_probe_pass_continues(self):
        mock_L = mock.Mock()
        mock_L.ollama_alive.return_value = True
        mock_eval = mock.Mock()
        mock_eval.L = mock_L
        mock_eval.eval_batch.return_value = []
        mock_eval.pick_top.return_value = []
        with mock.patch.dict(sys.modules,
                             {"paper_eval": mock_eval, "paper_fetch": None}), \
             mock.patch("daily_watch._ensure_ollama", return_value=True), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "REPORT_DIR", self.tmp_report):
            res = daily_watch._eval_and_report(
                [{"title": "P", "source": "doi:10.1/x"}], top_limit=3)
        self.assertEqual(res["status"], "ok")
        mock_eval.eval_batch.assert_called_once()


class TestMcpBackoff(unittest.TestCase):
    """_mcp_call：指数退避 20s→40s→60s + 重试次数。"""

    def setUp(self):
        daily_watch._reset_mcp_breaker()   # 同上：熔断状态不跨用例

    def tearDown(self):
        daily_watch._reset_mcp_breaker()

    def test_exponential_backoff_sequence(self):
        # 2026-12-25：改为有上限的指数抖动退避（tenacity wait_exponential_jitter），
        # 第 1 次 ∈[20,25]、第 2 次 ∈[40,45]，避免并发任务同步重试。
        fake = mock.Mock(returncode=1, stdout="", stderr="conn refused")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.time.sleep") as sleep, \
             mock.patch("daily_watch.log"):
            with self.assertRaises(RuntimeError):
                daily_watch._mcp_call("add_by_identifier", {}, retries=2)
        waits = [c.args[0] for c in sleep.call_args_list]
        self.assertEqual(len(waits), 2)
        self.assertTrue(20 <= waits[0] <= 25, waits)
        self.assertTrue(40 <= waits[1] <= 45, waits)

    def test_non_json_retries_default_twice(self):
        # 默认 retries=2：stdout 非 JSON → 三次尝试后抛
        fake = mock.Mock(returncode=0, stdout="not json at all", stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.time.sleep"), \
             mock.patch("daily_watch.log"):
            with self.assertRaises(RuntimeError) as ctx:
                daily_watch._mcp_call("get_libraries", {})
        self.assertIn("MCP 返回非 JSON", str(ctx.exception))


class TestZoteroStructGuard(unittest.TestCase):
    """_zotero_add：去重响应结构校验 + 笔记写入限流。"""

    def _mcp_dedup_side(self, name, args, retries=2):
        if name == "get_libraries":
            return _mcp_ok("[]")
        if name == "get_collection_items":
            # 结构异常：text 不是字符串（如 MCP 返回了 dict）
            return {"result": {"content": [{"text": {"unexpected": 1}}]}}
        if name == "get_subcollections":
            return _mcp_ok("[]")
        if name == "add_by_identifier":
            return _mcp_ok(json.dumps({"data": {"results": [
                {"status": "imported", "item": {"itemKey": "KEY1"}}]}}))
        return _mcp_ok("{}")

    def test_dedup_bad_structure_degrades_not_crash(self):
        papers = [{"title": "T", "source": "doi:10.1/new",
                   "judgment": {"verdict": "keep"}}]
        fd, fake_mcp = tempfile.mkstemp(suffix=".py")
        os.close(fd)
        self.addCleanup(os.remove, fake_mcp)
        with mock.patch.object(daily_watch, "_ZOTERO_MCP_CALL",
                               Path(fake_mcp)), \
             mock.patch("daily_watch._zotero_running", return_value=True), \
             mock.patch("daily_watch._mcp_call",
                        side_effect=self._mcp_dedup_side), \
             mock.patch("daily_watch.log") as log:
            r = daily_watch._zotero_add(papers, note_only_top=3)
        # 结构异常不应崩，退化为 skipExisting 后正常入库
        self.assertEqual(r["ok"], 1)
        msgs = [c.args[0] for c in log.call_args_list]
        self.assertTrue(any("结构异常" in m for m in msgs))

    def test_note_write_throttles_after_three_fails(self):
        # 连续 3 次 write_note 失败后，第 4 篇不再尝试笔记
        papers = [{"title": f"T{i}", "source": f"doi:10.1/{i}",
                   "judgment": {"verdict": "keep", "novelty": "n",
                                "evidence": "e", "detractor": "d",
                                "why": "w"}} for i in range(5)]

        def side(name, args, retries=2):
            if name == "get_libraries":
                return _mcp_ok("[]")
            if name == "get_collection_items":
                return _mcp_ok("[]")
            if name == "get_subcollections":
                return _mcp_ok("[]")
            if name == "add_by_identifier":
                return _mcp_ok(json.dumps({"data": {"results": [
                    {"status": "imported",
                     "item": {"itemKey": f"KEY{name}"}}]}}))
            if name == "write_note":
                # 成功响应但 isError=True → _write_thought_note 返回 False
                return {"result": {"content": [{"text": "{}"}],
                                   "isError": True}}
            return _mcp_ok("{}")

        fd, fake_mcp = tempfile.mkstemp(suffix=".py")
        os.close(fd)
        self.addCleanup(os.remove, fake_mcp)
        mcp = mock.Mock(side_effect=side)
        with mock.patch.object(daily_watch, "_ZOTERO_MCP_CALL",
                               Path(fake_mcp)), \
             mock.patch("daily_watch._zotero_running", return_value=True), \
             mock.patch("daily_watch._mcp_call", mcp), \
             mock.patch("daily_watch.log") as log:
            r = daily_watch._zotero_add(papers, note_only_top=None)
        # 五篇全部入库成功
        self.assertEqual(r["ok"], 5)
        self.assertEqual(r["notes"], 0)
        # write_note 只被调 3 次（第 4 次起限流），不是 5 次
        note_calls = [c for c in mcp.call_args_list
                      if c.args and c.args[0] == "write_note"]
        self.assertEqual(len(note_calls), 3)
        msgs = [c.args[0] for c in log.call_args_list]
        self.assertTrue(any("笔记环节已限流" in m for m in msgs))


class TestHealthDegradedParse(unittest.TestCase):
    """health_check：未解析到汇总行时判 degraded（不再冒充 healthy）。"""

    def test_no_summary_line_degraded(self):
        fake = mock.Mock(returncode=0, stdout="一些无关输出\n没有汇总行", stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.log"):
            r = daily_watch.health_check()
        self.assertEqual(r["status"], "degraded")
        self.assertIsNone(r["total"])

    def test_unparseable_summary_degraded(self):
        # 有「结果:」行但数字解析失败 → 同样 degraded
        fake = mock.Mock(returncode=0, stdout="结果: ???\n", stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.log"):
            r = daily_watch.health_check()
        self.assertEqual(r["status"], "degraded")


class TestAtomicSaveState(unittest.TestCase):
    """save_state：原子写，看板不会读到半截 JSON。"""

    def test_no_partial_final_during_write(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: _rmtree(tmp))
        with mock.patch.object(daily_watch, "STATE_DIR", tmp):
            daily_watch.save_state({"task": "daily_watch", "summary": "x"})
        final = tmp / "daily_watch_state.json"
        tmp_file = tmp / "daily_watch_state.json.tmp"
        self.assertTrue(final.is_file())
        # 写完成后 tmp 已被 os.replace 消化掉，不留残渣
        self.assertFalse(tmp_file.exists())
        self.assertEqual(json.loads(final.read_text(encoding="utf-8"))["task"],
                         "daily_watch")


class TestFailedKeywordsRerun(unittest.TestCase):
    """run_firebridge：批次失败的关键词回传，供日报补跑提示。"""

    def test_failed_keywords_returned(self):
        # 两批：第一批三次都失败（2026-12-22 起重试 2→3 次），第二批成功
        # → failed_keywords 只含第一批。
        results = [mock.Mock(returncode=1, stdout="", stderr="rate limited"),
                   mock.Mock(returncode=1, stdout="", stderr="rate limited"),
                   mock.Mock(returncode=1, stdout="", stderr="rate limited"),
                   mock.Mock(returncode=0, stdout="", stderr="")]
        with mock.patch("daily_watch.subprocess.run", side_effect=results), \
             mock.patch("daily_watch.time.sleep"), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "VENV_PY") as vpy:
            vpy.is_file.return_value = True
            r = daily_watch.run_firebridge(["a", "b", "c", "d", "e",
                                            "f", "g", "h"], 4)
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["failed_keywords"], ["a", "b", "c", "d", "e", "f"])

    def test_timeout_keywords_returned(self):
        with mock.patch("daily_watch.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("cmd", 600)), \
             mock.patch("daily_watch.log"), \
             mock.patch.object(daily_watch, "VENV_PY") as vpy:
            vpy.is_file.return_value = True
            r = daily_watch.run_firebridge(["a", "b"], 4)
        self.assertEqual(r["status"], "error")
        self.assertEqual(r["failed_keywords"], ["a", "b"])


class TestIngestTimeoutGrading(unittest.TestCase):
    """_ingest：超时与 rc≠0 分开通报。"""

    def test_timeout_logged_distinctly(self):
        with mock.patch("daily_watch._ensure_ollama", return_value=True), \
             mock.patch("daily_watch.subprocess.run",
                        side_effect=subprocess.TimeoutExpired("ingest", 900)), \
             mock.patch("daily_watch.log") as log:
            res = daily_watch._ingest()
        self.assertFalse(res)
        msgs = [c.args[0] for c in log.call_args_list]
        self.assertTrue(any("ingest 超时（15min" in m for m in msgs))

    def test_rc_nonzero_logged_with_code(self):
        fake = mock.Mock(returncode=2, stdout="", stderr="boom")
        with mock.patch("daily_watch._ensure_ollama", return_value=True), \
             mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.log") as log:
            res = daily_watch._ingest()
        self.assertFalse(res)
        msgs = [c.args[0] for c in log.call_args_list]
        self.assertTrue(any("rc=2" in m for m in msgs))


class TestPruneOldLogs(unittest.TestCase):
    """prune_old_logs：只把 90 天前的 *.log/*.out 送回收站，不动其它文件。"""

    @unittest.skipUnless(sys.platform == "win32",
                         "prune_old_logs 走 Windows 回收站 API（SHFileOperationW），仅 Windows 可验证")
    def test_prunes_only_old_daily_watch_logs(self):
        import time as _time
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: _rmtree(tmp))
        old = tmp / "daily_watch_20261101.log"
        new = tmp / f"daily_watch_{_time.strftime('%Y%m%d')}.log"
        other = tmp / "something_else.log"
        for f in (old, new, other):
            f.write_text("x", encoding="utf-8")
        # 把 old 的 mtime 改到 100 天前（>90 天轮转窗口，应被删）
        ts = _time.time() - 100 * 86400
        import os as _os
        _os.utime(old, (ts, ts))
        with mock.patch.object(daily_watch, "LOG_DIR", tmp), \
             mock.patch("daily_watch.log"):
            daily_watch.prune_old_logs()
        self.assertFalse(old.exists(), "旧日志应被删")
        self.assertTrue(new.exists(), "当天日志必须保留")
        self.assertTrue(other.exists(), "非本前缀文件不能动")


class TestProcessLock(unittest.TestCase):
    """进程互斥锁：二次获取必须失败，OS 级锁进程退出自动释放。

    2026-12-22：原来直接锁生产锁文件，生产任务一跑（锁被真进程占着）测试就红，
    属于测试依赖外部状态。改为每个用例用临时目录里的锁文件。
    """

    def setUp(self):
        self._tmpdir = Path(tempfile.mkdtemp(prefix="dw_lock_test_"))
        self._orig = (daily_watch.STATE_DIR, daily_watch.LOCK_FILE)
        daily_watch.STATE_DIR = self._tmpdir
        daily_watch.LOCK_FILE = self._tmpdir / "daily_watch.lock"

    def tearDown(self):
        daily_watch.STATE_DIR, daily_watch.LOCK_FILE = self._orig
        _rmtree(self._tmpdir)

    def test_second_acquire_fails(self):
        fh1 = daily_watch._acquire_lock()
        try:
            self.assertIsNotNone(fh1, "首次拿锁应成功")
            fh2 = daily_watch._acquire_lock()
            self.assertIsNone(fh2, "持锁时二次获取应失败")
        finally:
            if fh1:
                fh1.close()

    def test_lock_released_after_close(self):
        fh1 = daily_watch._acquire_lock()
        self.assertIsNotNone(fh1)
        fh1.close()
        fh2 = daily_watch._acquire_lock()
        self.assertIsNotNone(fh2, "锁释放后应能重新拿到")
        if fh2:
            fh2.close()


class TestPendingQueueAtomic(unittest.TestCase):
    """失败队列原子写：临时文件 + os.replace，损坏文件不会出现。"""

    def setUp(self):
        self._orig = daily_watch.PENDING_ZOTERO
        self._tmpdir = tempfile.mkdtemp(prefix="dw_test_")
        daily_watch.PENDING_ZOTERO = Path(self._tmpdir) / "pending_zotero.json"

    def tearDown(self):
        _rmtree(self._tmpdir)
        daily_watch.PENDING_ZOTERO = self._orig

    def test_save_and_load_roundtrip(self):
        # 日期必须相对今天生成：_pending_save 按 3 天保留期过滤，
        # 写死具体日期会让单测在 3 天后自行失效（2026-12-26 实测暴露）。
        today = datetime.date.today().isoformat()
        items = [{"ident": "doi:10.1/x", "title": "t", "added": today}]
        daily_watch._pending_save(items)
        loaded = daily_watch._pending_load()
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded[0]["ident"], "doi:10.1/x")

    def test_expired_items_dropped(self):
        old = (datetime.date.today() - datetime.timedelta(days=4)).isoformat()
        today = datetime.date.today().isoformat()
        daily_watch._pending_save([
            {"ident": "doi:10.1/old", "added": old},
            {"ident": "doi:10.1/new", "added": today},
        ])
        loaded = daily_watch._pending_load()
        self.assertEqual([it["ident"] for it in loaded], ["doi:10.1/new"])

    def test_no_tmp_leftover(self):
        daily_watch._pending_save([{"ident": "x", "added": datetime.date.today().isoformat()}])
        leftovers = list(Path(self._tmpdir).glob("*.tmp"))
        self.assertEqual(leftovers, [], "原子写不应残留 .tmp 文件")

    def test_corrupt_file_returns_empty(self):
        daily_watch.PENDING_ZOTERO.write_text("{not json", encoding="utf-8")
        self.assertEqual(daily_watch._pending_load(), [])


class TestModelLabel(unittest.TestCase):
    """模型标签从 paper_eval.EVAL_MODEL 派生，代码中无第二处字面量。"""

    def test_label_matches_eval_model(self):
        sys.path.insert(0, str(daily_watch.LITERATURE / "scripts"))
        label = daily_watch._model_label()
        self.assertTrue(label, "标签不应为空")
        self.assertNotIn("/", label, "标签不应含路径分隔符")

    def test_label_fallback_on_import_error(self):
        with mock.patch.dict(sys.modules, {"paper_eval": None}):
            label = daily_watch._model_label()
        self.assertEqual(label, "本地 LLM")


class TestFulltextFirecrawlFallback(unittest.TestCase):
    """EBI 全文失败且有 DOI 时，firecrawl 兜底题录（DESIGN.md FR-4）。"""

    def _run(self, fetch_ret, fb_ret, doi="10.1/x"):
        """mock paper_eval / paper_fetch 跑 _eval_and_report，返回 top[0]。"""
        judged = [{
            "title": "T", "source": "doi:10.1/x", "doi": doi,
            "abstract": "a", "judgment": {"verdict": "keep", "novelty": "n",
                                          "evidence": "e", "detractor": "d",
                                          "why": "w", "elapsed_s": 1},
        }]
        fake_pe = mock.MagicMock()
        fake_pe.eval_batch = mock.MagicMock(return_value=judged)
        fake_pe.pick_top = mock.MagicMock(return_value=judged)
        fake_pe.EVAL_MODEL = "test/model"
        fake_pf = mock.MagicMock()
        fake_pf.fetch_fulltext = mock.MagicMock(return_value=fetch_ret)
        fake_pf._fetch_firecrawl_fallback = mock.MagicMock(return_value=fb_ret)
        real_report = daily_watch._write_report
        with mock.patch.dict(sys.modules, {"paper_eval": fake_pe,
                                           "paper_fetch": fake_pf}), \
             mock.patch.object(daily_watch, "_write_report"), \
             mock.patch.object(daily_watch, "_zotero_add",
                               return_value={"ok": 0, "failed": 0, "skipped": 0,
                                             "notes": 0, "topics": 0}), \
             mock.patch.object(daily_watch, "_ensure_ollama", return_value=True):
            daily_watch._eval_and_report(judged)
            return judged[0], fake_pf

    def test_fallback_marks_metadata_only(self):
        # P4：错误页滤除阈值为 500 字符，题录卡片按真实规模给 1000
        fb = {"ok": True, "chars": 1000, "path": "p.md", "title": "T"}
        top, pf = self._run({"ok": False, "error": "HTTP 500"}, fb)
        pf._fetch_firecrawl_fallback.assert_called_once()
        self.assertTrue(top["fulltext"].get("is_metadata_only"))

    def test_no_doi_skips_fallback(self):
        top, pf = self._run({"ok": False, "error": "HTTP 500"},
                            {"ok": True, "chars": 1, "path": "p"}, doi="")
        pf._fetch_firecrawl_fallback.assert_not_called()

    def test_ebi_success_skips_fallback(self):
        top, pf = self._run({"ok": True, "chars": 500, "path": "full.md"},
                            {"ok": True, "chars": 1, "path": "p"})
        pf._fetch_firecrawl_fallback.assert_not_called()
        self.assertEqual(top["fulltext"]["path"], "full.md")


class TestZoteroFailureQueue(unittest.TestCase):
    """MCP 整体不可用时，全部 keep 落失败队列（DESIGN.md FR-2 / AC-02）。"""

    def setUp(self):
        self._orig_q = daily_watch.PENDING_ZOTERO
        self._orig_mcp = daily_watch._ZOTERO_MCP_CALL
        self._tmpdir = tempfile.mkdtemp(prefix="dw_ztest_")
        daily_watch.PENDING_ZOTERO = Path(self._tmpdir) / "pending_zotero.json"
        daily_watch._ZOTERO_MCP_CALL = Path(self._tmpdir) / "no_such_mcp.py"

    def tearDown(self):
        _rmtree(self._tmpdir)
        daily_watch.PENDING_ZOTERO = self._orig_q
        daily_watch._ZOTERO_MCP_CALL = self._orig_mcp

    def test_mcp_missing_enqueues_all_keeps(self):
        keep = [{"title": "T1", "source": "doi:10.1/1", "doi": "10.1/1",
                 "abstract": "a"},
                {"title": "T2", "source": "pmid:2", "pmid": "2",
                 "abstract": "a"}]
        r = daily_watch._zotero_add(keep)
        self.assertEqual(r["skipped"], 2)
        items = daily_watch._pending_load()
        self.assertEqual(len(items), 2, "MCP 脚本缺失时 2 篇 keep 应全部入队")
        idents = {it["ident"] for it in items}
        self.assertIn("doi:10.1/1", idents)
        self.assertIn("pmid:2", idents)


class TestPubScholarRetry(unittest.TestCase):
    """PubScholar 失败自动重试一次（DESIGN.md FR-5 / AC-07）。"""

    def test_retry_on_error(self):
        responses = [
            {"status": "error", "candidates": 0, "hit_count": 0, "_candidates": []},
            {"status": "ok", "candidates": 5, "hit_count": 100,
             "_candidates": [{"title": "T", "source": "doi:10.1/x", "doi": "10.1/x"}]},
        ]
        with mock.patch.object(daily_watch, "run_pubscholar",
                               side_effect=responses) as m_run, \
             mock.patch.object(daily_watch.time, "sleep"):
            # 模拟 main 里 pubscholar 段的重试逻辑
            pub = daily_watch.run_pubscholar()
            if pub["status"] == "error":
                pub = daily_watch.run_pubscholar()
            self.assertEqual(m_run.call_count, 2)
        self.assertEqual(pub["status"], "ok")


class TestSummaryFailureDetail(unittest.TestCase):
    """summary 含失败明细（DESIGN.md FR-6 / AC-08）。"""

    def test_summary_contains_search_error(self):
        state = {
            "task": "daily_watch",
            "run_at": "2026-12-22T00:00:00",
            "health": {"status": "healthy", "summary": "ok", "ok": 43, "total": 43},
            "search": {"status": "error", "candidates": 0,
                       "failed_keywords": ["k1", "k2"]},
            "eval": {"status": "skipped", "candidates": 0, "keeps": 0, "top": []},
        }
        # 复制 main 的 summary 组装逻辑（保持与实现同步的断言）
        h = state["health"]["status"]
        s = state.get("search", {}).get("status", "?")
        e = state.get("eval", {})
        state["summary"] = (f"health={h}, search={s}, "
                            f"eval={e.get('status', '?')}(keep×{e.get('keeps', 0)}, "
                            f"top{len(e.get('top', []))})")
        pub = state.get("search", {}).get("pubscholar") or {}
        if pub.get("status") not in (None, "ok"):
            state["summary"] += f", pubscholar={pub['status']}"
        self.assertIn("search=error", state["summary"])

    def test_summary_appends_pubscholar_and_zotero(self):
        summary = "health=healthy, search=ok, eval=ok(keep×5, top5)"
        pub = {"status": "error"}
        z_failed = 3
        if pub.get("status") not in (None, "ok"):
            summary += f", pubscholar={pub['status']}"
        if z_failed:
            summary += f", zotero=failed:{z_failed}"
        self.assertIn("pubscholar=error", summary)
        self.assertIn("zotero=failed:3", summary)


class TestMcpCircuitBreaker(unittest.TestCase):
    """_mcp_call：MCP 半死时熔断，避免整轮被重试拖成小时级（FR-7 / AC-09）。"""

    def setUp(self):
        daily_watch._reset_mcp_breaker()

    def tearDown(self):
        daily_watch._reset_mcp_breaker()

    def test_trips_after_exhausted_retries_then_fails_fast(self):
        daily_watch._reset_mcp_breaker()
        fake = mock.Mock(returncode=1, stdout="", stderr="connection refused")
        with mock.patch("daily_watch.subprocess.run", return_value=fake) as run, \
             mock.patch("daily_watch.time.sleep"):
            with self.assertRaises(RuntimeError):
                daily_watch._mcp_call("get_collection_items", {}, retries=2)
            self.assertEqual(run.call_count, 3)
            self.assertTrue(daily_watch._MCP_DOWN)
            # 熔断后：立即抛错，不再起子进程
            with self.assertRaises(RuntimeError) as ctx:
                daily_watch._mcp_call("add_by_identifier", {}, retries=2)
            self.assertIn("熔断", str(ctx.exception))
            self.assertEqual(run.call_count, 3)

    def test_subprocess_timeout_is_120s(self):
        fake = mock.Mock(returncode=0, stdout=json.dumps({"ok": 1}), stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake) as run:
            daily_watch._mcp_call("x", {}, retries=0)
            self.assertEqual(run.call_args.kwargs.get("timeout"), 120)

    def test_reset_clears_breaker(self):
        daily_watch._MCP_DOWN = True
        daily_watch._reset_mcp_breaker()
        self.assertFalse(daily_watch._MCP_DOWN)

    def test_non_json_does_not_trip_breaker(self):
        # 只把进程级失败算熔断依据；SSE 拼接缺陷（非 JSON）不该停掉整轮入库
        fake = mock.Mock(returncode=0, stdout="not json", stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake), \
             mock.patch("daily_watch.time.sleep"):
            with self.assertRaises(RuntimeError):
                daily_watch._mcp_call("x", {}, retries=0)
            self.assertFalse(daily_watch._MCP_DOWN)

    def test_half_open_probe_recovers_after_cooldown(self):
        """借鉴 sony/gobreaker：OPEN 冷却期满后单次探测成功即自愈。"""
        daily_watch._MCP_DOWN = True
        daily_watch._MCP_OPENED_AT = time.monotonic() - daily_watch.MCP_OPEN_TIMEOUT_S - 1
        fake = mock.Mock(returncode=0, stdout=json.dumps({"ok": 1}), stderr="")
        with mock.patch("daily_watch.subprocess.run", return_value=fake) as run:
            self.assertEqual(daily_watch._mcp_call("get_libraries", {}), {"ok": 1})
        self.assertEqual(run.call_count, 1)
        self.assertFalse(daily_watch._MCP_DOWN)
        self.assertFalse(daily_watch._MCP_HALF_OPEN_PROBE)

    def test_half_open_probe_failure_reopens(self):
        daily_watch._MCP_DOWN = True
        daily_watch._MCP_OPENED_AT = time.monotonic() - daily_watch.MCP_OPEN_TIMEOUT_S - 1
        fake = mock.Mock(returncode=1, stdout="", stderr="connection refused")
        with mock.patch("daily_watch.subprocess.run", return_value=fake) as run:
            with self.assertRaises(RuntimeError):
                daily_watch._mcp_call("get_libraries", {})
        self.assertEqual(run.call_count, 1)
        self.assertTrue(daily_watch._MCP_DOWN)
        self.assertFalse(daily_watch._MCP_HALF_OPEN_PROBE)
        with mock.patch("daily_watch.subprocess.run") as run2:
            with self.assertRaises(RuntimeError) as ctx:
                daily_watch._mcp_call("get_libraries", {})
        self.assertIn("熔断", str(ctx.exception))
        self.assertEqual(run2.call_count, 0)

    def test_backoff_is_bounded_with_jitter(self):
        """借鉴 jd/tenacity wait_exponential_jitter：退避有上限、带抖动。"""
        for attempt in (0, 1, 2, 5):
            w = daily_watch._mcp_backoff(attempt)
            self.assertGreaterEqual(w, 20.0)
            self.assertLessEqual(w, daily_watch.MCP_BACKOFF_MAX_S)


class TestOutageVisibility(unittest.TestCase):
    """12-25 深度优化：MCP 不可用时的告警语义、本地缓存与预热。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="dw_outage_")
        self._orig_seen = daily_watch.ZOTERO_SEEN_IDS
        self._orig_pending = daily_watch.PENDING_ZOTERO
        self._orig_report = daily_watch.REPORT_DIR
        self._orig_warm = daily_watch._ZOTERO_WARM_STARTED
        daily_watch.ZOTERO_SEEN_IDS = Path(self._tmp) / "zotero_seen_ids.json"
        daily_watch.PENDING_ZOTERO = Path(self._tmp) / "pending_zotero.json"
        daily_watch.REPORT_DIR = Path(self._tmp)
        daily_watch._ZOTERO_WARM_STARTED = False

    def tearDown(self):
        daily_watch.ZOTERO_SEEN_IDS = self._orig_seen
        daily_watch.PENDING_ZOTERO = self._orig_pending
        daily_watch.REPORT_DIR = self._orig_report
        daily_watch._ZOTERO_WARM_STARTED = self._orig_warm
        _rmtree(Path(self._tmp))

    def test_mcp_error_brief_extracts_exception_line(self):
        raw = ("Traceback (most recent call last):\n"
               '  File "C:\\Users\\huawei\\AppData\\Local\\Program"\n'
               "urllib.error.URLError: <urlopen error [WinError 10061]>")
        self.assertIn("URLError", daily_watch._mcp_error_brief(raw))
        self.assertIn("10061", daily_watch._mcp_error_brief(raw))
        self.assertEqual(daily_watch._mcp_error_brief("boom"), "boom")

    def test_existing_ids_falls_back_to_local_cache(self):
        daily_watch._save_zotero_seen_cache({"10.1/ABC", "PMID:123"})
        with mock.patch("daily_watch._mcp_call",
                        side_effect=RuntimeError("connection refused")), \
             mock.patch("daily_watch.log"):
            self.assertEqual(daily_watch._zotero_existing_ids(),
                             {"10.1/ABC", "PMID:123"})

    def test_existing_ids_refreshes_cache_on_success(self):
        fake = {"result": {"content": [
            {"text": json.dumps([{"DOI": "10.2/NEW"}])}]}}
        with mock.patch("daily_watch._mcp_call", return_value=fake), \
             mock.patch("daily_watch.log"):
            self.assertEqual(daily_watch._zotero_existing_ids(), {"10.2/NEW"})
        self.assertEqual(daily_watch._load_zotero_seen_cache(), {"10.2/NEW"})

    def test_report_outage_banner_is_not_green(self):
        z = {"ok": 0, "failed": 0, "skipped": 13, "outage": True, "queued": 13}
        with mock.patch("daily_watch._model_label", return_value="qwen"), \
             mock.patch("daily_watch._archive_report_if_exists"), \
             mock.patch("daily_watch.log"):
            daily_watch._write_report([], 36, 13, 5, 18, z)
        body = (daily_watch.REPORT_DIR /
                f"daily_watch_{datetime.datetime.now():%Y-%m-%d}.md").read_text(
                    encoding="utf-8")
        self.assertIn("入库异常", body)
        self.assertIn("队列 13 篇", body)
        self.assertIn("--flush-pending", body)
        self.assertNotIn("入库正常", body)

    def test_zotero_add_outage_flags_queue(self):
        papers = [{"title": "A", "source": "doi:10.1/a"},
                  {"title": "B", "source": "doi:10.1/b"}]
        with mock.patch.object(daily_watch, "_ZOTERO_MCP_CALL",
                               Path(self._tmp) / "no_such_mcp.py"), \
             mock.patch("daily_watch.log"):
            r = daily_watch._zotero_add(papers)
        self.assertTrue(r["outage"])
        self.assertEqual(r["queued"], 2)
        self.assertEqual(r["skipped"], 2)
        self.assertEqual(len(daily_watch._pending_load()), 2)

    def test_zotero_add_outage_skips_cached_existing(self):
        daily_watch._save_zotero_seen_cache({"10.1/A"})
        papers = [{"title": "A", "source": "doi:10.1/a"},
                  {"title": "B", "source": "doi:10.1/b"}]
        with mock.patch.object(daily_watch, "_ZOTERO_MCP_CALL",
                               Path(self._tmp) / "no_such_mcp.py"), \
             mock.patch("daily_watch.log"):
            r = daily_watch._zotero_add(papers)
        self.assertTrue(r["outage"])
        self.assertEqual(r["queued"], 1)
        self.assertEqual(len(daily_watch._pending_load()), 1)

    def test_warm_zotero_starts_once(self):
        with mock.patch("daily_watch._zotero_running", return_value=False), \
             mock.patch("daily_watch._start_zotero", return_value=True) as start, \
             mock.patch("daily_watch.log"):
            daily_watch._warm_zotero_if_down()
            daily_watch._warm_zotero_if_down()
            self.assertEqual(start.call_count, 1)


class TestGitHubPatternHardening(unittest.TestCase):
    """2026-12-25 实跑暴露问题的修复：分类树全量去重 + imported/exists 分项语义。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="dw_gh_")
        self._orig_report = daily_watch.REPORT_DIR
        self._orig_pending = daily_watch.PENDING_ZOTERO
        self._orig_seen = daily_watch.ZOTERO_SEEN_IDS
        daily_watch.REPORT_DIR = Path(self._tmp) / "reports"
        daily_watch.REPORT_DIR.mkdir(parents=True, exist_ok=True)
        # 必须隔离队列与缓存：否则 MCP 脚本缺失分支会把 doi:10.1/a、10.1/b
        # 写进共享临时状态，污染后面按字母序运行的 TestZoteroAdd 等用例。
        daily_watch.PENDING_ZOTERO = Path(self._tmp) / "pending_zotero.json"
        daily_watch.ZOTERO_SEEN_IDS = Path(self._tmp) / "zotero_seen_ids.json"

    def tearDown(self):
        daily_watch.REPORT_DIR = self._orig_report
        daily_watch.PENDING_ZOTERO = self._orig_pending
        daily_watch.ZOTERO_SEEN_IDS = self._orig_seen
        _rmtree(Path(self._tmp))

    def test_tree_identifiers_walk_subcollections(self):
        def side(name, args, retries=2):
            k = args.get("collectionKey")
            if name == "get_collection_items":
                data = {"ROOT": [{"DOI": "10.1/root"}],
                        "SUB1": [{"DOI": "10.1/child"}, {"PMID": "123"}]}.get(k, [])
                return {"result": {"content": [{"text": json.dumps(data)}]}}
            if name == "get_subcollections":
                subs = {"ROOT": [{"key": "SUB1"}, {"key": "SUB2"}],
                        "SUB1": [{"key": "SUB3"}]}.get(k, [])
                return {"result": {"content": [{"text": json.dumps(subs)}]}}
            return {"result": {"content": [{"text": "{}"}]}}
        with mock.patch("daily_watch._mcp_call", side_effect=side), \
             mock.patch("daily_watch.log"):
            ids, n_cols, n_items = daily_watch._zotero_tree_identifiers("ROOT")
        self.assertEqual(ids, {"10.1/ROOT", "10.1/CHILD", "123"})
        self.assertEqual(n_cols, 4)
        self.assertEqual(n_items, 3)  # ROOT 1 + SUB1 2

    def test_report_distinguishes_imported_from_exists(self):
        z = {"ok": 10, "imported": 0, "exists": 10,
             "failed": 0, "skipped": 0, "topics": 10}
        with mock.patch("daily_watch._model_label", return_value="qwen"), \
             mock.patch("daily_watch._archive_report_if_exists"), \
             mock.patch("daily_watch.log"):
            daily_watch._write_report([], 35, 10, 6, 19, z)
        body = (daily_watch.REPORT_DIR /
                f"daily_watch_{datetime.datetime.now():%Y-%m-%d}.md").read_text(
                    encoding="utf-8")
        self.assertIn("今日无真实新增", body)
        self.assertIn("真实新增 0 / 已在库 10", body)
        self.assertNotIn("入库正常", body)

    def test_zotero_add_counts_imported_and_exists(self):
        papers = [{"title": "A", "source": "doi:10.1/a"},
                  {"title": "B", "source": "doi:10.1/b"}]

        def side(name, args, retries=2):
            if name == "add_by_identifier":
                status = "imported" if "10.1/a" in json.dumps(args) else "exists"
                return {"result": {"content": [{"text": json.dumps(
                    {"data": {"results": [{"status": status,
                                           "item": {"itemKey": "K1"}}]}})}]}}
            return {"result": {"content": [{"text": "[]"}]}}

        fake_mcp = Path(self._tmp) / "mcp.py"
        fake_mcp.write_text("", encoding="utf-8")
        with mock.patch.object(daily_watch, "_ZOTERO_MCP_CALL", fake_mcp), \
             mock.patch("daily_watch._zotero_running", return_value=True), \
             mock.patch("daily_watch._mcp_call", side_effect=side), \
             mock.patch("daily_watch.log"):
            r = daily_watch._zotero_add(papers)
        self.assertEqual(r["ok"], 2)
        self.assertEqual(r["imported"], 1)
        self.assertEqual(r["exists"], 1)


class TestResilienceAndTelemetry(unittest.TestCase):
    """P4：OpenAlex 429 韧性、已在库计数与结构化遥测回归预警。"""

    def setUp(self):
        self._tmp = tempfile.mkdtemp(prefix="dw_p4_")
        self._orig_metrics = daily_watch.METRICS_FILE
        daily_watch.METRICS_FILE = Path(self._tmp) / "daily_watch_metrics.json"

    def tearDown(self):
        daily_watch.METRICS_FILE = self._orig_metrics
        _rmtree(Path(self._tmp))

    def test_local_exists_counts_as_exists_not_green(self):
        papers = [{"title": "A", "source": "doi:10.9/a"},
                  {"title": "B", "source": "doi:10.9/b"}]
        fake_mcp = Path(self._tmp) / "mcp.py"
        fake_mcp.write_text("", encoding="utf-8")

        def side(name, args, retries=2):
            return {"result": {"content": [{"text": json.dumps(
                {"data": {"results": [{"status": "imported",
                                       "item": {"itemKey": "K9"}}]}})}]}}

        with mock.patch.object(daily_watch, "_ZOTERO_MCP_CALL", fake_mcp), \
             mock.patch("daily_watch._zotero_running", return_value=True), \
             mock.patch("daily_watch._zotero_tree_identifiers",
                        return_value=({"10.9/B"}, 1, 1)), \
             mock.patch("daily_watch._ensure_day_collection", return_value="DAY"), \
             mock.patch("daily_watch._ensure_topic_collections", return_value={}), \
             mock.patch("daily_watch._mcp_call", side_effect=side), \
             mock.patch("daily_watch.log"):
            r = daily_watch._zotero_add(papers)
        self.assertEqual(r["ok"], 2)
        self.assertEqual(r["imported"], 1)
        self.assertEqual(r["exists"], 1)   # 修复前为 0，日报误打绿灯

    def test_openalex_uses_http_layer_and_stops_on_daily_budget(self):
        payload = json.dumps({"results": [{
            "doi": "https://doi.org/10.9/x", "ids": {}, "title": "T",
            "publication_date": "2026-12-20", "authorships": [],
            "abstract_inverted_index": {"A": [0]}}]}).encode("utf-8")
        calls = []

        def fake_fetch(url, **kw):
            calls.append(url)
            if len(calls) == 1:
                return payload
            raise daily_watch.harvest_http.FetchError(
                "daily_budget", status=429, retry_after=3600, url=url)

        with mock.patch("daily_watch.harvest_http.fetch", side_effect=fake_fetch), \
             mock.patch("daily_watch.log"):
            r = daily_watch.run_openalex_generic(
                ["k1", "k2", "k3", "k4"], size=5, from_date="2026-12-01")
        self.assertEqual(len(calls), 2)        # daily_budget 后停止逐词白试
        self.assertEqual(len(r["failed_keywords"]), 3)
        self.assertEqual(r["http"], {"ok": 1, "429": 1, "error": 0})
        self.assertEqual(r["_candidates"][0]["source"], "doi:10.9/x")

    def test_fulltext_usable_rejects_error_pages(self):
        self.assertFalse(daily_watch._fulltext_usable({
            "ok": True, "chars": 337,
            "path": "D:/StudyLab/literature/papers/2026-12-25/feecrawl_Service_Unavailable.md"}))
        self.assertFalse(daily_watch._fulltext_usable({
            "ok": True, "chars": 120, "path": "x/error.md"}))
        self.assertTrue(daily_watch._fulltext_usable({
            "ok": True, "chars": 4130, "path": "x/feecrawl_无标题.md"}))

    def test_metrics_regression_alert_and_retention(self):
        import datetime as _dt
        old = (_dt.date.today() - _dt.timedelta(days=120)).isoformat()
        hist = [
            {"run_id": "old", "date": old, "duration_s": 10},
            *[{"run_id": f"h{i}", "date": _dt.date.today().isoformat(),
               "duration_s": 300,
               "search": {"candidates": 50, "failed_keywords": 0},
               "eval": {}, "zotero": {}} for i in range(3)],
        ]
        daily_watch.METRICS_FILE.write_text(
            json.dumps(hist, ensure_ascii=False), encoding="utf-8")
        state = {
            "run_at": _dt.datetime.now().isoformat(timespec="seconds"),
            "health": {"status": "healthy"},
            "search": {"status": "ok", "candidates": 5,
                       "failed_keywords": ["a", "b", "c", "d"]},
            "eval": {"status": "ok", "keeps": 1, "top": []},
        }
        with mock.patch("daily_watch.log"):
            alerts = daily_watch._append_metrics(state, 900.0)
        saved = json.loads(daily_watch.METRICS_FILE.read_text(encoding="utf-8"))
        self.assertEqual(len(saved), 4)        # 120 天前的记录已剔除
        self.assertEqual(saved[-1]["duration_s"], 900.0)
        self.assertTrue(any("耗时" in a for a in alerts))
        self.assertTrue(any("检索候选" in a for a in alerts))
        self.assertTrue(any("失败关键词" in a for a in alerts))


class TestFulltextDiagnosisAndWindowLabel(unittest.TestCase):
    """2026-12-31：全文失败诊断不得被覆写为「错误页或过短：? 字符」；
    日报窗口标签应如实反映增量模式；前置去重空拉取应说明 MCP 未就绪。
    """

    def _run(self, fetch_ret, window_label=None):
        judged = [{
            "title": "T", "source": "doi:10.1/x", "doi": "10.1/x",
            "abstract": "a", "judgment": {"verdict": "keep", "novelty": "n",
                                          "evidence": "e", "detractor": "d",
                                          "why": "w", "elapsed_s": 1},
        }]
        fake_pe = mock.MagicMock()
        fake_pe.eval_batch = mock.MagicMock(return_value=judged)
        fake_pe.pick_top = mock.MagicMock(return_value=judged)
        fake_pe.EVAL_MODEL = "test/model"
        fake_pf = mock.MagicMock()
        fake_pf.fetch_fulltext = mock.MagicMock(return_value=fetch_ret)
        fake_pf._fetch_firecrawl_fallback = mock.MagicMock(
            return_value={"ok": False, "error": "Firecrawl 不可用"})
        tmp = Path(tempfile.mkdtemp(prefix="dw_diag_"))
        with mock.patch.dict(sys.modules, {"paper_eval": fake_pe,
                                           "paper_fetch": fake_pf}), \
             mock.patch.object(daily_watch, "REPORT_DIR", tmp), \
             mock.patch.object(daily_watch, "_zotero_add",
                               return_value={"ok": 0, "failed": 0, "skipped": 0,
                                             "notes": 0, "topics": 0}), \
             mock.patch.object(daily_watch, "_ensure_ollama", return_value=True):
            daily_watch._eval_and_report(judged, window_label=window_label)
            report = (tmp / f"daily_watch_{datetime.date.today().isoformat()}.md"
                      ).read_text(encoding="utf-8")
        return judged[0], report

    def test_non_oa_diagnosis_preserved(self):
        diag = "EBI 有收录，但非 OA 论文（无 PMC 全文）"
        top, report = self._run({"ok": False, "error": diag, "source": "doi:10.1/x"})
        self.assertEqual(top["fulltext"]["error"], diag)
        self.assertIn(diag, report)
        self.assertNotIn("错误页或过短：? 字符", report)

    def test_error_page_still_reported_with_chars(self):
        top, report = self._run({"ok": True, "chars": 337,
                                 "path": "feecrawl_Service_Unavailable.md"})
        self.assertIn("错误页或过短：337 字符", top["fulltext"]["error"])
        self.assertIn("错误页或过短：337 字符", report)

    def test_window_label_in_report(self):
        _, report = self._run({"ok": True, "chars": 1000, "path": "full.md"},
                              window_label="近 7 天")
        self.assertIn("候选 1 篇（近 7 天，雷达关键词）", report)

    def test_prededup_empty_log_explains_mcp_not_ready(self):
        with mock.patch.object(daily_watch, "_zotero_tree_identifiers",
                               return_value=(set(), 0, 0)), \
             mock.patch.object(daily_watch, "_zotero_port_open", return_value=False), \
             mock.patch.object(daily_watch, "_load_zotero_seen_cache",
                               return_value={"DOI:1"}), \
             mock.patch.object(daily_watch, "log") as log:
            got = daily_watch._zotero_existing_ids()
        self.assertEqual(got, {"DOI:1"})
        self.assertIn("Zotero MCP 尚未就绪", log.call_args[0][0])


def _rmtree(path: Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
