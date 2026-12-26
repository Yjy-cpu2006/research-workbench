"""dw_prescreen 轻量预筛的独立单测（P4-R2）。"""
import unittest

import daily_watch
import dw_prescreen


def _p(title, query="q", abstract=""):
    return {"title": title, "_query": query, "abstract": abstract}


class TestPrescreen(unittest.TestCase):
    def test_no_truncation_when_under_limit(self):
        items = [_p("A", "q1"), _p("B", "q2")]
        out, stat = dw_prescreen.prescreen(items, 20)
        self.assertEqual(out, items)
        self.assertIs(out[0], items[0])
        self.assertFalse(stat["applied"])
        self.assertEqual(stat["dropped"], 0)

    def test_truncates_with_per_query_floor(self):
        items = ([_p("Chlorella cultivation", "q1")] * 3
                 + [_p("Marine algae protein", "q2")] * 3
                 + [_p("Unrelated note", "q3")] * 3)
        out, stat = dw_prescreen.prescreen(items, 5)
        self.assertEqual(len(out), 5)
        self.assertEqual(stat["in"], 9)
        self.assertEqual(stat["dropped"], 4)
        self.assertTrue(stat["applied"])
        # 每个 query 保底 1 篇
        self.assertEqual({p["_query"] for p in out}, {"q1", "q2", "q3"})
        # 相关性高的排前面
        self.assertIn("Chlorella", out[0]["title"])

    def test_focus_chlorella_boosts_target(self):
        a = _p("Chlorella vulgaris lipid", "q1")
        b = _p("Microalgae lipid extraction", "q1")
        self.assertGreater(dw_prescreen.prescreen_score(a, True),
                           dw_prescreen.prescreen_score(b, True))
        self.assertGreater(dw_prescreen.prescreen_score(a, True),
                           dw_prescreen.prescreen_score(a, False))

    def test_empty_abstract_is_safe(self):
        self.assertEqual(dw_prescreen.prescreen_score({"title": ""}), 0.0)
        out, _ = dw_prescreen.prescreen([{"_query": "q"}], 0)
        self.assertEqual(out, [{"_query": "q"}])

    def test_budget_constants_match_local_machine(self):
        # 本机可用内存约 5.4GB、单篇评估 17-20s，上限须 <=20
        self.assertLessEqual(daily_watch.EVAL_MAX, 20)
        self.assertLessEqual(daily_watch.EVAL_PER_KW, 2)


if __name__ == "__main__":
    unittest.main()
