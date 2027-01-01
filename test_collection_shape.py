# -*- coding: utf-8 -*-
"""MCP 列表响应形状兼容回归测试（2026-12-28，DESIGN 5.36）。

背景：Zotero MCP 的 get_subcollections / get_collection_items 响应从裸数组
改为 {"pagination": {...}, "results": [...]}。daily_watch 旧代码只认裸数组，
把「有子分类」误判成「没有」→ 每次运行都新建 9 个主题桶 + 当天日期桶，
12-27/28 在「文献雷达」根下堆出 111 个重复空分类。

运行：python -m unittest test_collection_shape -v
"""
import json
import unittest
from unittest import mock

import daily_watch


def _ok(text):
    return {"result": {"content": [{"text": json.dumps(text)}]}}


class TestMCPListShapes(unittest.TestCase):
    def test_shapes(self):
        self.assertEqual(daily_watch._mcp_list(_ok([1])), [1])
        self.assertEqual(daily_watch._mcp_list(_ok({"results": [2]})), [2])
        self.assertEqual(
            daily_watch._mcp_list(_ok({"data": {"results": [3]}})), [3])
        self.assertEqual(
            daily_watch._mcp_list(_ok({"subcollections": [4]})), [4])
        self.assertIsNone(daily_watch._mcp_list(_ok({"weird": 1})))
        self.assertIsNone(daily_watch._mcp_list(
            {"result": {"content": [{"text": {"not": "str"}}]}}))


class TestEnsureDayCollection(unittest.TestCase):
    def _run(self, response):
        calls = []

        def mcp(name, args, retries=1):
            calls.append(name)
            if name == "get_subcollections":
                return response
            if name == "create_collection":
                return _ok({"key": "NEW"})
            return _ok({})

        with mock.patch("daily_watch._mcp_call", side_effect=mcp), \
             mock.patch("daily_watch.log"):
            got = daily_watch._ensure_day_collection("PARENT", "2026-12-28")
        return got, calls

    def test_paginated_shape_reuses_existing(self):
        resp = _ok({"pagination": {"total": 1}, "results": [
            {"name": "2026-12-28", "key": "DAY1"}]})
        got, calls = self._run(resp)
        self.assertEqual(got, "DAY1")
        self.assertNotIn("create_collection", calls)

    def test_unknown_shape_does_not_create(self):
        got, calls = self._run(_ok({"weird": 1}))
        self.assertIsNone(got)
        self.assertNotIn("create_collection", calls)

    def test_empty_results_creates_once(self):
        got, calls = self._run(_ok({"pagination": {"total": 0}, "results": []}))
        self.assertEqual(got, "NEW")
        self.assertEqual(calls.count("create_collection"), 1)


class TestEnsureTopicCollections(unittest.TestCase):
    def test_paginated_shape_no_duplicate_creates(self):
        names = [n for n, _ in daily_watch.TOPIC_KEYWORDS] + [
            daily_watch.TOPIC_FALLBACK]
        subs = [{"name": n, "key": f"K{i}"} for i, n in enumerate(names)]
        calls = []

        def mcp(name, args, retries=1):
            calls.append(name)
            if name == "get_subcollections":
                return _ok({"pagination": {"total": len(subs)}, "results": subs})
            return _ok({"key": "NEW"})

        with mock.patch("daily_watch._mcp_call", side_effect=mcp), \
             mock.patch("daily_watch.log"):
            keys = daily_watch._ensure_topic_collections("PARENT")
        self.assertEqual(len(keys), len(names))
        self.assertNotIn("create_collection", calls)

    def test_mcp_failure_fails_closed(self):
        calls = []

        def mcp(name, args, retries=1):
            calls.append(name)
            raise RuntimeError("mcp down")

        with mock.patch("daily_watch._mcp_call", side_effect=mcp), \
             mock.patch("daily_watch.log"):
            keys = daily_watch._ensure_topic_collections("PARENT")
        self.assertEqual(keys, {})
        self.assertNotIn("create_collection", calls)

    def test_unknown_shape_fails_closed(self):
        calls = []

        def mcp(name, args, retries=1):
            calls.append(name)
            return _ok({"weird": 1})

        with mock.patch("daily_watch._mcp_call", side_effect=mcp), \
             mock.patch("daily_watch.log"):
            keys = daily_watch._ensure_topic_collections("PARENT")
        self.assertEqual(keys, {})
        self.assertNotIn("create_collection", calls)


class TestTreeIdentifiersShape(unittest.TestCase):
    def test_paginated_subcollections_recursed(self):
        def side(name, args, retries=2):
            k = args.get("collectionKey")
            if name == "get_collection_items":
                data = {"ROOT": [{"DOI": "10.1/root"}],
                        "SUB1": [{"DOI": "10.1/child"}]}.get(k, [])
                return _ok(data)
            if name == "get_subcollections":
                subs = {"ROOT": {"pagination": {}, "results": [
                    {"key": "SUB1"}]}}.get(k, {"pagination": {}, "results": []})
                return _ok(subs)
            return _ok({})

        with mock.patch("daily_watch._mcp_call", side_effect=side), \
             mock.patch("daily_watch.log"):
            ids, n_cols, n_items = daily_watch._zotero_tree_identifiers("ROOT")
        self.assertEqual(ids, {"10.1/ROOT", "10.1/CHILD"})
        self.assertEqual(n_cols, 2)
        self.assertEqual(n_items, 2)


if __name__ == "__main__":
    unittest.main()
