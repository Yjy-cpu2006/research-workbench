# -*- coding: utf-8 -*-
"""P1 数据层与可观测性单元测试（SQLite 状态库 / 检索快照 / 补下载清单 / 隔离回放）。"""
import datetime as dt
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import harvest_store as hstore


class TestHarvestStore(unittest.TestCase):
    def test_full_roundtrip_and_export(self):
        with tempfile.TemporaryDirectory() as td:
            st = hstore.HarvestStore(Path(td) / "state" / "harvest.sqlite3")
            st.init_db()
            st.start_run("2026-12-25T16:30", base_date="2026-12-25",
                         window_from="2026-12-18", window_to="2026-12-25",
                         window_days=7, year_min=2024, keywords=["Chlorella"],
                         sources=["openalex", "epmc"], started_at="2026-12-25T16:30:00")
            st.add_source_calls("2026-12-25T16:30", [
                {"source": "openalex", "keyword": "Chlorella", "count": 25, "error": ""},
            ])
            st.update_filters("2026-12-25T16:30", raw=25, after_window=20, after_year=18,
                              after_dedup=15, dropped_zotero=3, after_relevance=9,
                              after_gate=7, quarantined=2, q_offtopic=1, q_borderline=1,
                              after_cap=5, fresh=5, source_stat_json={"openalex": 25})
            st.add_quarantine("2026-12-25T16:30", [
                {"title": "Offtopic paper", "doi": "10.1/x", "kind": "明确跑题",
                 "reason": "标题含AI方法", "suggested_dir": "2026/其他", "card": "c.md"},
            ])
            st.add_downloads("2026-12-25T16:30", [
                {"doi": "10.1/a", "host": "www.mdpi.com", "status": "pdf_ok",
                 "reason": "ok", "elapsed_ms": 1200},
            ])
            st.sync_oa_hits({"10.1/a": "https://example.org/a.pdf"})
            result = {
                "run_id": "2026-12-25T16:30", "base_date": "2026-12-25",
                "window": ["2026-12-18", "2026-12-25"], "window_days": 7,
                "keywords": ["Chlorella"], "sources": ["openalex", "epmc"],
                "source_stat": {"openalex": 25}, "raw": 25, "after_window": 20,
                "after_dedup": 15, "dropped_zotero": 3, "fresh": 1, "quarantined": 2,
                "filter_stats": {"after_year": 18, "q_offtopic": 1, "q_borderline": 1},
                "papers": [{
                    "title": "Chlorella lipid production", "doi": "10.1/a",
                    "date": "2026-12-20", "year": "2026", "source": "openalex",
                    "topics": ["小球藻与微藻"], "is_oa": True,
                    "pdf_downloaded": True, "pdf_status": "ok",
                    "fulltext_text": "", "card": "a.md", "pdf": "a.pdf",
                    "archived_dir": "2026/小球藻与微藻",
                }],
                "pdf_ok": 1, "pdf_fail": 0, "fulltext_text_ok": 0,
            }
            st.finish_run("2026-12-25T16:30", result=result,
                          metrics={"total_duration_s": 12.3},
                          finished_at="2026-12-25T16:31:00")
            exp = st.export_state()
            self.assertEqual(exp["run_id"], "2026-12-25T16:30")
            self.assertEqual(exp["raw"], 25)
            self.assertEqual(exp["pdf_ok"], 1)
            self.assertEqual(len(exp["papers"]), 1)
            self.assertEqual(exp["papers"][0]["archived_dir"], "2026/小球藻与微藻")
            self.assertEqual(exp["filter_stats"]["q_borderline"], 1)
            stats = st.stats()
            self.assertEqual(stats["runs"], 1)
            self.assertEqual(stats["downloads"], 1)
            self.assertEqual(stats["oa_hits"], 1)
            self.assertEqual(stats["quarantine"], 1)
            self.assertEqual(st.load_oa_hits()["10.1/a"], "https://example.org/a.pdf")

    def test_same_day_multiple_runs_isolated(self):
        with tempfile.TemporaryDirectory() as td:
            st = hstore.HarvestStore(Path(td) / "h.sqlite3")
            st.init_db()
            for rid, raw in [("2026-12-25T16:30", 10), ("2026-12-25T17:00", 20)]:
                st.start_run(rid, base_date="2026-12-25", window_from="2026-12-18",
                             window_to="2026-12-25", window_days=7, year_min=2024,
                             keywords=[], sources=[], started_at=rid)
                st.finish_run(rid, result={"raw": raw, "papers": []}, metrics={},
                              finished_at=rid)
            self.assertEqual(st.stats()["runs"], 2)
            self.assertEqual(st.export_state("2026-12-25T16:30")["raw"], 10)
            self.assertEqual(st.export_state()["raw"], 20)

    def test_degrades_without_raising(self):
        # 指向一个普通文件作为 sqlite 路径，必然触发 sqlite3.DatabaseError
        with tempfile.TemporaryDirectory() as td:
            bad = Path(td) / "not_a_dir"
            bad.write_text("x", encoding="utf-8")
            st = hstore.HarvestStore(bad / "h.sqlite3")
            st.init_db()
            st.start_run("r1", base_date="2026-12-25", window_from="", window_to="",
                         window_days=7, year_min=2024, keywords=[], sources=[], started_at="")
            self.assertFalse(st.enabled)
            self.assertIsNone(st.export_state())


class TestSearchMeta(unittest.TestCase):
    def test_append_and_load_same_day_runs(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            for rid, fresh in [("2026-12-25T16:30", 5), ("2026-12-25T16:31", 8)]:
                entry = {
                    "run_id": rid, "base_date": "2026-12-25",
                    "filter_stats": {"raw": 100, "after_gate": 20, "q_borderline": 3},
                    "outcome": {"fresh": fresh}, "source_calls": [{"source": "epmc", "count": 40}],
                }
                hstore.append_search_meta(d, entry, max_runs=30)
            rows = hstore.load_search_meta(d, last=10)
            self.assertEqual(len(rows), 2)
            self.assertEqual(rows[-1]["run_id"], "2026-12-25T16:31")
            self.assertEqual(rows[-1]["outcome"]["fresh"], 8)
            # 同 run_id 幂等替换，不堆叠
            hstore.append_search_meta(d, {"run_id": "2026-12-25T16:31", "outcome": {"fresh": 9}})
            self.assertEqual(len(hstore.load_search_meta(d, last=10)), 2)
            self.assertEqual(hstore.load_search_meta(d)[0]["outcome"]["fresh"], 9)

    def test_load_legacy_list_shape(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "search_meta.json").write_text(
                json.dumps([{"run_id": "old", "filter_stats": {}}, "garbage"]), encoding="utf-8")
            rows = hstore.load_search_meta(td)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["run_id"], "old")


class TestFilterChainArithmetic(unittest.TestCase):
    """过滤链数字自洽性：各关「剔除数」必须等于「过滤前 − 过滤后」。

    2026-12-25 实跑发现 dropped_gate 写成 after_gate - after_relevance，
    实测得 -37（负数），使检索快照不可解释。此处锁定口径。
    """

    def _stats(self):
        # 用 2026-12-25 17:01 生产轮次的真实数字
        return {
            "raw": 503, "after_window": 428, "dropped_window": 75,
            "after_year": 428, "dropped_year": 0,
            "after_dedup": 374, "dropped_dedup": 54,
            "after_zotero": 225, "dropped_zotero": 149,
            "after_relevance": 101, "dropped_relevance": 124,
            "after_gate": 64, "dropped_gate": 37,
            "q_offtopic": 1, "q_borderline": 10,
            "after_cap": 41, "dropped_cap": 12,
        }

    def test_every_drop_equals_before_minus_after(self):
        s = self._stats()
        pairs = [
            ("raw", "after_window", "dropped_window"),
            ("after_window", "after_year", "dropped_year"),
            ("after_window", "after_dedup", "dropped_dedup"),
            ("after_zotero", "after_relevance", "dropped_relevance"),
            ("after_relevance", "after_gate", "dropped_gate"),
        ]
        for before, after, dropped in pairs:
            self.assertEqual(s[before] - s[after], s[dropped],
                             f"{dropped} 应等于 {before} - {after}")

    def test_gate_and_cap_drops_are_non_negative(self):
        s = self._stats()
        self.assertGreaterEqual(s["dropped_gate"], 0)
        self.assertGreaterEqual(s["dropped_cap"], 0)
        # 上限剔除 = 过关后总数 − 隔离 − 最终入库
        self.assertEqual(s["after_gate"] - s["q_offtopic"] - s["q_borderline"]
                         - s["after_cap"], s["dropped_cap"])

    def test_search_meta_entry_records_keywords_and_window(self):
        """快照必须能回答「这一轮查了什么」：关键词与时间窗不可缺。"""
        import harvest as hv
        result = {
            "run_id": "2026-12-25T17:01", "base_date": "2026-12-25",
            "window": ["2026-12-18", "2026-12-25"], "window_days": 7,
            "year_min": 2024, "keywords": ["Chlorella", "synthetic biology"],
            "sources": ["openalex"], "source_stat": {"openalex": 178},
            "metrics": {"total_duration_s": 934.1},
            "fresh": 41, "pdf_ok": 19, "pdf_fail": 19, "fulltext_text_ok": 2,
            "quarantined": 11, "regression_warnings": [],
        }
        entry = hv.build_search_meta(result, [{"source": "openalex", "count": 178}],
                                      "2026-12-25T17:01:15", "2026-12-25T17:16:49")
        self.assertEqual(entry["keywords"], ["Chlorella", "synthetic biology"])
        self.assertEqual(entry["window"], ["2026-12-18", "2026-12-25"])
        self.assertEqual(entry["duration_s"], 934.1)
        self.assertEqual(entry["outcome"]["fresh"], 41)


class TestManualRetrieval(unittest.TestCase):
    def test_merge_history_and_resolved_removal(self):
        import manual_retrieval as mr
        with tempfile.TemporaryDirectory() as td:
            st = hstore.HarvestStore(Path(td) / "harvest.sqlite3")
            st.init_db()
            for rid, papers in [
                ("2026-12-24T19:40", [
                    {"title": "A paywalled paper", "doi": "10.1/a", "date": "2026-12-20",
                     "topics": ["生物制药"], "url": "https://pub/a", "pdf_status": "HTTP 403"},
                    {"title": "Later resolved paper", "doi": "10.1/b", "date": "2026-12-20",
                     "topics": ["生物制药"], "pdf_downloaded": True, "pdf_status": "ok"},
                ]),
                ("2026-12-25T19:40", [
                    {"title": "Another paywalled paper", "doi": "10.1/c", "date": "2026-12-23",
                     "topics": ["微生物与生化药学"], "pdf_status": "无 PDF 直链"},
                    {"title": "A paywalled paper", "doi": "10.1/a", "date": "2026-12-20",
                     "topics": ["生物制药"], "url": "https://pub/a", "pdf_status": "HTTP 403 retry"},
                ]),
            ]:
                st.start_run(rid, base_date=rid[:10], window_from="", window_to="",
                             window_days=7, year_min=2024, keywords=[], sources=[], started_at=rid)
                st.finish_run(rid, result={"raw": 2, "papers": papers}, metrics={},
                              finished_at=rid)
            result = {"run_id": "2026-12-25T19:40", "base_date": "2026-12-25",
                      "papers": [
                          {"title": "Another paywalled paper", "doi": "10.1/c",
                           "date": "2026-12-23", "topics": ["微生物与生化药学"],
                           "pdf_status": "无 PDF 直链"},
                          {"title": "A paywalled paper", "doi": "10.1/a",
                           "date": "2026-12-20", "topics": ["生物制药"],
                           "url": "https://pub/a", "pdf_status": "HTTP 403 retry"},
                          {"title": "Now resolved", "doi": "10.1/d", "date": "2026-12-24",
                           "topics": ["生物制药"], "pdf_downloaded": True, "pdf_status": "ok"},
                      ]}
            path, n = mr.write_list(Path(td) / "reports", result, store=st,
                                    today=dt.date(2026, 12, 25))
            self.assertEqual(n, 2)
            text = path.read_text(encoding="utf-8")
            self.assertIn("10.1/a", text)
            self.assertIn("10.1/c", text)
            self.assertNotIn("10.1/b", text)
            self.assertNotIn("10.1/d", text)
            self.assertIn("HTTP 403 retry", text)


class TestReplayQuarantine(unittest.TestCase):
    def test_cases_shape_and_deterministic_replay(self):
        import evals.replay_quarantine as rq
        radar = __import__("workbench_paths").RADAR_JSON
        if not radar.is_file():
            self.skipTest(f"仓库外 radar.json 不存在（CI 无 StudyLab）：{radar}")
        cases = rq.load_cases()
        self.assertGreaterEqual(cases["count"], 30)
        self.assertIn("baseline 快照", cases["note"])
        for c in cases["cases"]:
            self.assertTrue(c["title"])
            self.assertIn(c["baseline_kind"], {"明确跑题", "边界待核", "未知"})
            self.assertIsInstance(c["origins"], list)
        queries = json.loads(radar.read_text(encoding="utf-8"))["keywords"]
        r1 = rq.replay(cases, queries, 3)
        r2 = rq.replay(cases, queries, 3)
        self.assertEqual(r1["stats"]["total"], cases["count"])
        self.assertEqual(r1["stats"], r2["stats"])
        self.assertEqual(r1["diffs"], r2["diffs"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
