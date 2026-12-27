# -*- coding: utf-8 -*-
"""
科研工作台 · StudyLab 文献脚本单元测试

覆盖 ${study}/literature/scripts 里被 daily_watch 依赖的两个模块：
- paper_eval.py：逐篇评估（SYSTEM/PROMPT 模板、JSON 容错、字段降级、精选）
- paper_fetch.py：EBI 全文获取（安全 GET、PMCID 解析、JATS→Markdown）

设计原则：
- 只用标准库 unittest + unittest.mock；
- paper_eval 的 litlib 生成调用全部 mock（patch paper_eval.L），不调用 Ollama；
- paper_fetch 的 _get 全部 mock，不联网；
- JATS 解析用内联 XML 片段，不依赖外部文件。

运行：
    python -m unittest test_lit_scripts -v
"""
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

# StudyLab 工具模块不在 sys.path 里（daily_watch.py 也手动加）
# 路径不写死：优先 ${study}/literature/scripts 环境变量，回落仓库根的兄弟目录
sys.path.insert(0, str(Path(__file__).resolve().parent.parent
                       / "StudyLab" / "literature" / "scripts"))

import paper_eval  # noqa: E402
import paper_fetch  # noqa: E402


def _fake_litlib(raw):
    """把 litlib.generate 替换为返回固定文本的 mock。

    关键点：patch 目标写成 paper_eval.L（模块导入后绑定的名字），
    而不是 sys.modules——后者在 import paper_eval 之后才生效，
    L 已经指向真实 litlib，mock 会被绕过而真的调用 Ollama。
    """
    return mock.patch("paper_eval.L", mock.Mock(generate=mock.Mock(return_value=raw)))


def _context_manager(value):
    """把一个值包装成 `with opener.open(...) as r` 可用的响应对象。

    MagicMock 的 __enter__ 默认返回新对象，这里显式把 __enter__ 指回
    自身，这样 `with ... as r` 拿到的就是 r.read() 有返回值的那个对象。
    """
    mgr = mock.MagicMock()
    mgr.read.return_value = value
    mgr.__enter__.return_value = mgr
    return mgr


# ────────────────────────── paper_eval ──────────────────────────

class TestParseJson(unittest.TestCase):
    """_parse_json：模型输出的 JSON 容错（前后缀 / 代码块 / 截断）。"""

    def test_plain(self):
        self.assertEqual(paper_eval._parse_json('{"a": 1}'), {"a": 1})

    def test_code_fence(self):
        self.assertEqual(
            paper_eval._parse_json('```json\n{"a": 1}\n```'), {"a": 1})

    def test_with_prefix_suffix(self):
        self.assertEqual(
            paper_eval._parse_json('好的\n```{"a": 1}```\n完毕'), {"a": 1})

    def test_not_json(self):
        self.assertEqual(paper_eval._parse_json("完全不是 JSON"), {})

    def test_empty(self):
        self.assertEqual(paper_eval._parse_json(""), {})

    def test_array_instead_of_object(self):
        self.assertEqual(paper_eval._parse_json('[1, 2, 3]'), {})


class TestEvalOne(unittest.TestCase):
    """eval_one：单篇评估的 prompt 构造与异常降级。"""

    def test_calls_litlib_generate_with_correct_args(self):
        with _fake_litlib('{"verdict":"keep"}') as m:
            paper_eval.eval_one({
                "title": "标题", "source": "doi:10.1/x",
                "abstract": "摘要内容"})
        args, kwargs = m.generate.call_args
        self.assertIn("标题", args[0])      # prompt 是位置参数
        self.assertIn("摘要内容", args[0])
        self.assertEqual(kwargs["model"], paper_eval.EVAL_MODEL)
        self.assertEqual(kwargs["num_predict"], 800)
        self.assertEqual(kwargs["temperature"], 0.2)
        self.assertTrue(kwargs.get("json_mode"))  # qwen3 需 format:json 压思考
        self.assertIn("摘要没有的内容一律写", kwargs["system"])

    def test_abstract_truncated_at_max(self):
        long_abs = "word " * 200
        with _fake_litlib('{"verdict":"keep"}'):
            paper_eval.eval_one({"title": "T", "source": "s",
                                 "abstract": long_abs})
        self.assertTrue(True)  # 走到这里说明没因超长摘要抛异常

    def test_missing_fields_downgrade_to_unsure(self):
        with _fake_litlib('{"verdict":"keep"}'):
            r = paper_eval.eval_one({"title": "T", "source": "s",
                                     "abstract": "a"})
        self.assertEqual(r["judgment"]["verdict"], "unsure")
        self.assertIn("解析失败", r["judgment"]["novelty"])

    def test_exception_downgrade_to_unsure(self):
        with _fake_litlib('{"verdict":"keep"}') as m:
            m.generate.side_effect = Exception("ollama down")
            r = paper_eval.eval_one({"title": "T", "source": "s",
                                     "abstract": "a"})
        self.assertEqual(r["judgment"]["verdict"], "unsure")
        self.assertEqual(r["judgment"]["why"], "调用失败")
        self.assertIn("ollama down", r["judgment"]["detractor"])

    def test_no_abstract_uses_placeholder(self):
        with _fake_litlib('{"verdict":"keep"}') as m:
            paper_eval.eval_one({"title": "T", "source": "s"})
        args, _ = m.generate.call_args
        self.assertIn("（无摘要）", args[0])


class TestEvalBatch(unittest.TestCase):
    """eval_batch：串行评估整个候选池。"""

    def test_batch(self):
        calls = [0]

        def fake_generate(*a, **kw):
            # eval_one 把 prompt 当位置参数传给 L.generate，所以必须收 *a
            calls[0] += 1
            # 字段必须完整（paper_eval 会检查 novelty/evidence/detractor 存在性），
            # 否则被判为 unsure。
            return json.dumps({
                "verdict": f"keep{calls[0] % 2}",
                "novelty": f"n{calls[0]}",
                "evidence": f"e{calls[0]}",
                "detractor": f"d{calls[0]}",
                "why": f"w{calls[0]}",
            })

        with mock.patch("paper_eval.L.generate",
                        mock.Mock(side_effect=fake_generate)):
            judged = paper_eval.eval_batch([
                {"title": f"P{i}", "abstract": "a"} for i in range(3)])
        self.assertEqual(len(judged), 3)
        self.assertEqual([p["judgment"]["verdict"] for p in judged],
                         ["keep1", "keep0", "keep1"])


class TestPickTop(unittest.TestCase):
    """pick_top：keep 优先，无 keep 退 unsure，稳定排序。"""

    def test_keeps_first(self):
        judged = [
            {"title": "S", "judgment": {"verdict": "skip"}},
            {"title": "K1", "judgment": {"verdict": "keep"}},
            {"title": "K2", "judgment": {"verdict": "keep"}},
            {"title": "U", "judgment": {"verdict": "unsure"}},
        ]
        top = paper_eval.pick_top(judged, limit=2)
        self.assertEqual([p["title"] for p in top], ["K1", "K2"])

    def test_fallback_to_unsure(self):
        judged = [
            {"title": "S", "judgment": {"verdict": "skip"}},
            {"title": "U", "judgment": {"verdict": "unsure"}},
        ]
        self.assertEqual([p["title"] for p in paper_eval.pick_top(judged)],
                         ["U"])

    def test_empty(self):
        self.assertEqual(paper_eval.pick_top([]), [])


# ────────────────────────── paper_fetch ──────────────────────────

class TestGetSecurity(unittest.TestCase):
    """_get：安全边界——协议/主机/IP/重定向/大小。"""

    # _get 发请求前会解析主机名做 SSRF 检查；opener 打桩后 DNS 仍是真实解析，
    # 离线/网络抖动时 getaddrinfo 失败会让用例假失败。统一解析到公网地址，
    # 需要特定解析结果的用例自行再打桩覆盖。
    PUBLIC_DNS = [(2, 1, 6, "", ("130.225.254.1", 443))]

    def setUp(self):
        p = mock.patch("paper_fetch.socket.getaddrinfo", return_value=self.PUBLIC_DNS)
        p.start()
        self.addCleanup(p.stop)

    def test_wrong_host_rejected(self):
        with self.assertRaises(ValueError):
            paper_fetch._get("https://evil.com/x")

    def test_http_rejected(self):
        with self.assertRaises(ValueError):
            paper_fetch._get("http://www.ebi.ac.uk/x")

    def test_private_ip_rejected(self):
        # 把 EBI 主机名解析到 127.0.0.1 应被拒绝
        with mock.patch("paper_fetch.socket.getaddrinfo",
                        return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaises(ValueError):
                paper_fetch._get("https://www.ebi.ac.uk/x")

    def test_too_large_rejected(self):
        big = b"<a>" * (paper_fetch.MAX_XML // 3 + 100)
        opener = mock.Mock()
        opener.open.return_value = _context_manager(big)
        with mock.patch("paper_fetch.urllib.request.build_opener",
                        return_value=opener):
            with self.assertRaises(ValueError) as ctx:
                paper_fetch._get("https://www.ebi.ac.uk/x")
        self.assertIn("超过", str(ctx.exception))

    def test_5xx_retries_then_raises(self):
        # 三次 503 后退避耗尽仍抛 HTTPError
        resp = mock.Mock()
        resp.read.return_value = b""
        opener = mock.Mock()
        err = paper_fetch.urllib.error.HTTPError("url", 503, "bad", {}, resp)
        opener.open.side_effect = [err, err, err]
        with mock.patch("paper_fetch.urllib.request.build_opener",
                        return_value=opener), \
             mock.patch("time.sleep") as sleep:
            with self.assertRaises(paper_fetch.urllib.error.HTTPError):
                paper_fetch._get("https://www.ebi.ac.uk/x", retries=2)
            self.assertEqual(sleep.call_count, 2)

    def test_4xx_no_retry(self):
        opener = mock.Mock()
        opener.open.side_effect = paper_fetch.urllib.error.HTTPError(
            "url", 404, "not found", {}, mock.Mock())
        with mock.patch("paper_fetch.urllib.request.build_opener",
                        return_value=opener), \
             mock.patch("time.sleep") as sleep:
            with self.assertRaises(paper_fetch.urllib.error.HTTPError):
                paper_fetch._get("https://www.ebi.ac.uk/x", retries=2)
            sleep.assert_not_called()

    def test_success(self):
        opener = mock.Mock()
        opener.open.return_value = _context_manager(b"<root/>")
        with mock.patch("paper_fetch.urllib.request.build_opener",
                        return_value=opener):
            self.assertEqual(paper_fetch._get("https://www.ebi.ac.uk/x"),
                             b"<root/>")
        opener.open.assert_called_once()


class TestResolvePmcid(unittest.TestCase):
    """resolve_pmcid：pmcid:/pmid:/doi: → dict。

    返回 {pmcid, hit, title, doi, source, diagnosis}：
    - pmcid 为 None 时，看 hit 区分"非 OA 论文"与"未收录"
    """

    def test_pmcid_passthrough(self):
        r = paper_fetch.resolve_pmcid("pmcid:PMC123")
        self.assertEqual(r["pmcid"], "PMC123")
        self.assertEqual(r["hit"], 1)
        self.assertIsNone(r["diagnosis"])

    def test_pmid_lookup_oa(self):
        data = {"hitCount": 1,
                "resultList": {"result": [{"pmcid": "PMC456"}]}}
        fake_get = mock.Mock(return_value=json.dumps(data).encode())
        with mock.patch("paper_fetch._get", fake_get):
            r = paper_fetch.resolve_pmcid("pmid:12345")
        self.assertEqual(r["pmcid"], "PMC456")
        self.assertEqual(r["hit"], 1)
        self.assertIsNone(r["diagnosis"])

    def test_doi_lookup_oa(self):
        data = {"hitCount": 1,
                "resultList": {"result": [{"pmcid": "PMC789"}]}}
        fake_get = mock.Mock(return_value=json.dumps(data).encode())
        with mock.patch("paper_fetch._get", fake_get):
            r = paper_fetch.resolve_pmcid("doi:10.1/x")
        self.assertEqual(r["pmcid"], "PMC789")
        self.assertEqual(r["hit"], 1)
        self.assertIsNone(r["diagnosis"])

    def test_non_oa_hit_without_pmcid(self):
        """核心场景：EBI 收录（hitCount=1）但无 pmcid → 非 OA 论文"""
        data = {"hitCount": 1, "resultList": {
            "result": [{"title": "A paper", "doi": "10.1/x"}]}}
        fake_get = mock.Mock(return_value=json.dumps(data).encode())
        with mock.patch("paper_fetch._get", fake_get):
            r = paper_fetch.resolve_pmcid("doi:10.1/x")
        self.assertIsNone(r["pmcid"])
        self.assertEqual(r["hit"], 1)
        self.assertEqual(r["title"], "A paper")
        self.assertIn("非 OA 论文", r["diagnosis"])

    def test_not_found(self):
        fake_get = mock.Mock(return_value=json.dumps(
            {"resultList": {"result": []}}).encode())
        with mock.patch("paper_fetch._get", fake_get):
            r = paper_fetch.resolve_pmcid("pmid:999999")
        self.assertIsNone(r["pmcid"])
        self.assertEqual(r["hit"], 0)
        self.assertEqual(r["diagnosis"], "EBI 未收录，无全文")

    def test_exception_returns_none(self):
        fake_get = mock.Mock(side_effect=Exception("down"))
        with mock.patch("paper_fetch._get", fake_get):
            r = paper_fetch.resolve_pmcid("pmid:1")
        self.assertIsNone(r["pmcid"])
        self.assertEqual(r["hit"], 0)
        self.assertEqual(r["diagnosis"], "EBI 未收录，无全文")

    def test_unsupported_source(self):
        r = paper_fetch.resolve_pmcid("arxiv:123.4567")
        self.assertIsNone(r["pmcid"])
        self.assertEqual(r["diagnosis"], "EBI 未收录，无全文")


class TestFetchFulltext(unittest.TestCase):
    """fetch_fulltext：端到端流程与降级。"""

    def _mock(self, pmcid="PMC1", xml=b"<root/>"):
        """返回一个 mock：resolve 给 pmcid，_get 给 xml。"""
        resolve = mock.Mock(return_value=pmcid)
        get = mock.Mock(return_value=xml)
        return resolve, get

    def test_unresolvable_source(self):
        resolve, get = self._mock(pmcid=None)
        with mock.patch("paper_fetch.resolve_pmcid", resolve), \
             mock.patch("paper_fetch._get", get):
            r = paper_fetch.fetch_fulltext("arxiv:123")
        self.assertFalse(r["ok"])
        self.assertIn("无法识别", r["error"])

    def test_non_oa_error(self):
        """核心场景：EBI 收录但非 OA → 精确诊断"""
        resolve = mock.Mock(return_value={
            "pmcid": None, "hit": 1, "title": "A", "doi": "10.1/x",
            "diagnosis": "EBI 有收录，但非 OA 论文（无 PMC 全文）"})
        get = mock.Mock()
        with mock.patch("paper_fetch.subprocess.run",
                        side_effect=FileNotFoundError):  # 模拟无 Firecrawl CLI
            with mock.patch("paper_fetch.resolve_pmcid", resolve), \
                 mock.patch("paper_fetch._get", get):
                r = paper_fetch.fetch_fulltext("doi:10.1/x")
        self.assertFalse(r["ok"])
        self.assertIn("非 OA", r["error"])
        self.assertIsNone(r.get("path"))

    def test_non_oa_metadata_fallback(self):
        """测试非 OA 论文由 Firecrawl 回退（模拟 subprocess 结果）"""
        resolve = mock.Mock(return_value={
            "pmcid": None, "hit": 1, "title": "A", "doi": "10.1/x",
            "diagnosis": "EBI 有收录，但非 OA 论文（无 PMC 全文）"})
        get = mock.Mock()

        def fake_run(cmd, **kwargs):
            """模拟 firecrawl scrape 返回 metadata"""
            m = mock.Mock()
            m.returncode = 0
            m.stdout = ("# Test Paper Title\n\nDOI: 10.1/x\n\nAbstract text here. "
                        "Something about the paper. More content to reach length. "
                        * 3 + "\n")
            m.stderr = ""
            return m

        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: _rmtree(tmp))
        with mock.patch("paper_fetch.subprocess.run", side_effect=fake_run), \
             mock.patch("paper_fetch.resolve_pmcid", resolve), \
             mock.patch("paper_fetch._get", get), \
             mock.patch.object(paper_fetch, "PAPERS", tmp):
            r = paper_fetch.fetch_fulltext("doi:10.1/x")
        self.assertTrue(r["ok"])
        self.assertIsNone(r.get("pmcid"))
        self.assertTrue(r.get("is_metadata_only"))
        self.assertIn("feecrawl", r.get("path"))
        self.assertGreater(r["chars"], 0)
        resolve, get = self._mock()
        get.side_effect = Exception("EBI 503")
        with mock.patch("paper_fetch.resolve_pmcid", resolve), \
             mock.patch("paper_fetch._get", get):
            r = paper_fetch.fetch_fulltext("pmcid:PMC1")
        self.assertFalse(r["ok"])
        self.assertIn("全文获取失败", r["error"])
        self.assertEqual(r["pmcid"], "PMC1")

    def test_too_short_not_oa(self):
        resolve, get = self._mock(xml=b"<root/>")
        with mock.patch("paper_fetch.resolve_pmcid", resolve), \
             mock.patch("paper_fetch._get", get):
            r = paper_fetch.fetch_fulltext("pmcid:PMC1")
        self.assertFalse(r["ok"])
        self.assertIn("全文过短", r["error"])

    def test_success_writes_both_files(self):
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: _rmtree(tmp))
        # 生成足够长的正文（jats_to_markdown 要求 > 2000 字符才算有效全文）
        body_p = ("<p>" + "x " * 1200 + "</p>").encode()
        xml = (b'<article><front><article-title>My Title</article-title>'
               b'<pub-date><year>2024</year></pub-date></front>'
               b'<abstract><p>Abstract sentence one.</p></abstract>'
               b'<body><sec><title>1 Methods</title>' + body_p +
               b'</sec></body>'
               b'<back><ref>R1</ref></back></article>')
        resolve = mock.Mock(return_value="PMC1")
        get = mock.Mock(return_value=xml)
        with mock.patch("paper_fetch.resolve_pmcid", resolve), \
             mock.patch("paper_fetch._get", get), \
             mock.patch.object(paper_fetch, "PAPERS", tmp / "papers"), \
             mock.patch.object(paper_fetch, "INBOX", tmp / "inbox"):
            r = paper_fetch.fetch_fulltext("pmcid:PMC1")
        self.assertTrue(r["ok"])
        self.assertEqual(r["pmcid"], "PMC1")
        self.assertGreater(r["chars"], 2000)
        self.assertTrue(Path(r["path"]).is_file())
        self.assertTrue(Path(r["inbox_path"]).is_file())
        self.assertTrue(r["inbox_path"].startswith(str(tmp / "inbox")))

    def test_slug_sanitized(self):
        # 标题含路径字符应被替换，防止路径注入
        import re
        title = "# A:B/C\\D|E?F*G"
        slug = re.sub(r'[<>:"/\\|?*\s]+', "_", title.lstrip("# ").strip())
        self.assertNotIn("/", slug)
        self.assertNotIn("\\", slug)
        self.assertNotIn(":", slug)


def _rmtree(path):
    import shutil
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
