# -*- coding: utf-8 -*-
"""test_harvest_http.py —— P3-1/P3-2 韧性层离线单元测试（纯 mock，不联网）。

运行：python -m unittest test_harvest_http -v
"""
import email.message
import io
import json
import ssl
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harvest_http as hh


class FakeResp:
    def __init__(self, data: bytes):
        self._data = data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self, n: int = 65536) -> bytes:
        out, self._data = self._data[:n], self._data[n:]
        return out


class TestHarvestHttp(unittest.TestCase):
    def test_retry_after_and_pdf_magic(self):
        self.assertEqual(hh.parse_retry_after("3"), 3.0)
        self.assertEqual(hh.parse_openalex_reason(b'{"reason":"daily_budget"}'), "daily_budget")
        self.assertEqual(hh.parse_body_retry_after(b'{"retryAfter":38}'), 38.0)
        self.assertEqual(hh.parse_body_retry_after(b'{"error":"x"}'), 0.0)
        self.assertTrue(hh.is_pdf(b"%PDF-1.7" + b"x" * 4000))
        self.assertFalse(hh.is_pdf(b"<html>" + b"x" * 4000))
        self.assertEqual(hh.host_of("https://api.openalex.org/works?x=1"), "api.openalex.org")

    def test_429_retry_after_respected(self):
        pol = hh.HostPolicy()
        hdr = email.message.Message()
        hdr["Retry-After"] = "2"
        err = urllib.error.HTTPError(
            "https://api.openalex.org/works", 429, "Too Many", hdr,
            io.BytesIO(b'{"reason":"requests_per_second"}'))
        calls = []

        timeouts = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append(1)
            timeouts.append(timeout)
            if len(calls) == 1:
                raise err
            return FakeResp(b"ok")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch("time.sleep") as sl:
            data = hh.fetch("https://api.openalex.org/works", retries=1, policy=pol)
            self.assertEqual(data, b"ok")
            self.assertEqual(len(calls), 2)
            self.assertTrue(all(isinstance(t, (int, float)) for t in timeouts))
            self.assertTrue(any(c.args and c.args[0] >= 2.0 for c in sl.call_args_list))

    def test_circuit_breaker_opens(self):
        pol = hh.HostPolicy()
        for _ in range(hh.FAIL_LIMIT["429"]):
            pol.note_failure("api.openalex.org", "429")
        self.assertEqual(pol.is_open("api.openalex.org"), "429")
        with self.assertRaises(hh.FetchError) as cm:
            hh.fetch("https://api.openalex.org/works", retries=0, policy=pol)
        self.assertIn("cooldown", cm.exception.reason)

    def test_cooldown_persistence_and_atomic_write(self):
        with tempfile.TemporaryDirectory() as td:
            cp = Path(td) / "cooldown.json"
            pol = hh.HostPolicy(cp)
            for _ in range(hh.FAIL_LIMIT["403"]):
                pol.note_failure("www.mdpi.com", "403")
            pol.save_cooldowns()
            self.assertEqual(hh.HostPolicy(cp).is_open("www.mdpi.com"), "403")
            target = Path(td) / "a.pdf"
            hh.atomic_write(target, b"%PDF-1.7" + b"x" * 4000)
            self.assertTrue(target.exists())
            self.assertFalse(target.with_name("a.pdf.part").exists())

    def test_retry_after_429_does_not_trip_breaker(self):
        """OpenAlex 匿名池带 Retry-After 的 429 应守约等待，不累计熔断。"""
        pol = hh.HostPolicy()
        hdr = email.message.Message()
        hdr["Retry-After"] = "35"
        err = urllib.error.HTTPError(
            "https://api.openalex.org/works", 429, "Too Many", hdr,
            io.BytesIO(b'{"error":"Rate limit exceeded","retryAfter":35}'))
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append(1)
            if len(calls) <= 2:
                raise err
            return FakeResp(b"ok")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch("time.sleep") as sl:
            data = hh.fetch("https://api.openalex.org/works", retries=0, policy=pol)
            self.assertEqual(data, b"ok")
            self.assertEqual(len(calls), 3)
            self.assertEqual(pol.is_open("api.openalex.org"), "")
            self.assertEqual(pol.snapshot()["api.openalex.org"]["fail_streak"], 0)
            self.assertGreaterEqual(
                sum(1 for c in sl.call_args_list if c.args and c.args[0] >= 35.0), 2)

    def test_body_retry_after_used(self):
        """无 Retry-After 头但响应体带 retryAfter 时同样生效。"""
        pol = hh.HostPolicy()
        hdr = email.message.Message()
        err = urllib.error.HTTPError(
            "https://api.openalex.org/works", 429, "Too Many", hdr,
            io.BytesIO(b'{"error":"Rate limit exceeded","retryAfter":38}'))
        calls = []

        def fake_urlopen(req, timeout=None, context=None):
            calls.append(1)
            if len(calls) == 1:
                raise err
            return FakeResp(b"ok")

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen), \
                mock.patch("time.sleep") as sl:
            self.assertEqual(hh.fetch("https://api.openalex.org/works", retries=0, policy=pol), b"ok")
            self.assertTrue(any(c.args and c.args[0] == 38.0 for c in sl.call_args_list))

    def test_mk_year_follows_real_date_and_clamps_future(self):
        """Europe PMC pubYear=2027 但 firstPublicationDate=2026-12-23 时按真实日期归档。"""
        import harvest_sources as hs
        p = hs._mk("T", "", [], 2027, "2026-12-23", "10.1/x", "", "",
                   "EuropePMC:PMC", "", "", False)
        self.assertEqual(p["year"], "2026")
        self.assertEqual(p["date"], "2026-12-23")
        p2 = hs._mk("T", "", [], 2030, "", "10.1/y", "", "", "X", "", "", False)
        self.assertLessEqual(int(p2["year"]), __import__("datetime").date.today().year)

    def test_pmc_fulltext_fallback_returns_text_ok(self):
        """PMC 全文 XML 兜底成功时 text_ok 必须为 True（修复 ok_text 误写）。"""
        import harvest
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            p = {"title": "T", "pmcid": "PMC123456", "doi": "", "pdf_candidates": []}
            body = "word " * 300
            with mock.patch("harvest.download_pdf", return_value=(False, "403")), \
                 mock.patch("harvest.hh.fetch", return_value=("<body>" + body + "</body>").encode("utf-8")), \
                 mock.patch("harvest.hs.xml_to_text", return_value=body):
                out = harvest._download_one(
                    p, td, "2026_T", td / "2026_T.pdf", td / "2026_T.fulltext.md",
                    use_unpaywall=False, per_paper_timeout=90, global_deadline=600,
                    dl_started=__import__("time").monotonic(), policy=hh.HostPolicy(), oa_hits={})
            self.assertEqual(out[3], True)
            self.assertTrue((td / "2026_T.fulltext.md").exists())

    def test_quarantine_manifest_compat(self):
        """同日多轮隔离清单：{"runs":[...]} 与旧版列表都能安全续写。"""
        import harvest
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "quarantine_manifest.json"
            p.write_text(json.dumps({"runs": [{"run_id": "2026-12-25T13:00"}]}), encoding="utf-8")
            self.assertEqual(len(harvest.load_quarantine_manifest(p)), 1)
            p.write_text(json.dumps([{"run_id": "2026-12-25T13:00"}]), encoding="utf-8")
            self.assertEqual(len(harvest.load_quarantine_manifest(p)), 1)
            p.write_text(json.dumps({"runs": ["bad", {"run_id": "ok"}]}), encoding="utf-8")
            self.assertEqual(len(harvest.load_quarantine_manifest(p)), 1)

    def test_max_bytes_guard(self):
        pol = hh.HostPolicy()
        with mock.patch("urllib.request.urlopen", return_value=FakeResp(b"x" * 20)), \
                self.assertRaises(hh.FetchError) as cm:
            hh.fetch("https://example.org/big.pdf", max_bytes=10, retries=0, policy=pol)
        self.assertIn("上限", cm.exception.reason)


class TestFetchUrlGuard(unittest.TestCase):
    """SSRF 防护：fetch 的 URL 来自外部 API 返回，不可信。"""

    def _fetch_must_not_connect(self, url):
        def boom(*a, **k):
            raise AssertionError("被拦截的 URL 不得发起请求: %s" % url)
        pol = hh.HostPolicy()
        with mock.patch("urllib.request.urlopen", side_effect=boom), \
                self.assertRaises(hh.FetchError) as cm:
            hh.fetch(url, retries=0, policy=pol)
        return cm.exception.reason

    def test_non_http_schemes_blocked(self):
        for u in ("file:///C:/Windows/win.ini", "ftp://example.org/x", "data:text/plain,hi",
                  "//example.org/x", "http:///no-host"):
            self.assertTrue(self._fetch_must_not_connect(u).startswith("blocked:"), u)

    def test_loopback_private_reserved_targets_blocked(self):
        for u in ("http://127.0.0.1:8777/", "http://localhost/x", "http://[::1]:11434/api/tags",
                  "http://10.0.0.5/", "http://192.168.1.1/", "http://172.16.0.1/",
                  "http://169.254.169.254/latest/meta-data/", "http://2130706433/",
                  "http://[::ffff:127.0.0.1]/", "http://0.0.0.0/"):
            self.assertTrue(self._fetch_must_not_connect(u).startswith("blocked:private-host"), u)

    def test_public_host_passes_guard(self):
        hh.assert_safe_url("https://api.openalex.org/works?x=1")
        hh.assert_safe_url("https://8.8.8.8/")     # getaddrinfo 无需 DNS

    def test_redirect_hop_is_validated(self):
        h = hh._SafeRedirectHandler()
        req = urllib.request.Request("https://example.org/a")
        with self.assertRaises(hh.FetchError):
            h.redirect_request(req, None, 302, "Found", {},
                               "http://127.0.0.1:23120/mcp")
        with self.assertRaises(hh.FetchError):
            h.redirect_request(req, None, 302, "Found", {}, "file:///C:/x")
        got = h.redirect_request(req, None, 302, "Found", {}, "https://example.org/b")
        self.assertEqual(got.full_url, "https://example.org/b")

    def test_tls_verification_is_on(self):
        self.assertTrue(hh._SSL.check_hostname)
        self.assertEqual(hh._SSL.verify_mode, ssl.CERT_REQUIRED)

    def test_default_opener_redirects_through_guard(self):
        opener = urllib.request._opener
        self.assertIsNotNone(opener)
        self.assertTrue(any(isinstance(h, hh._SafeRedirectHandler) for h in opener.handlers))

    def test_xml_with_dtd_is_rejected(self):
        self.assertEqual(hh.guard_xml("<feed><entry/></feed>"), "<feed><entry/></feed>")
        for bad in ('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><feed/>',
                    "<!doctype html><x/>", "<!ENTITY x 'y'>"):
            with self.assertRaises(hh.FetchError) as cm:
                hh.guard_xml(bad)
            self.assertEqual(cm.exception.reason, "blocked:xml-dtd")


if __name__ == "__main__":
    unittest.main()
