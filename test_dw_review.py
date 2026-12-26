"""R4：评估侧人工复核账本的单测（reality-gated，不自动改词表）。"""
import tempfile
import unittest
from pathlib import Path

import dw_review


class TestEvalReview(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="dw_review_")
        self.ledger = Path(self._tmp.name) / "eval_review.jsonl"

    def tearDown(self):
        self._tmp.cleanup()

    def test_record_and_dedup(self):
        r1 = dw_review.record_review(self.ledger, "10.1/ABC", "keep", "摘要：与小球藻相关")
        self.assertTrue(r1["recorded"])
        self.assertEqual(r1["total"], 1)
        r2 = dw_review.record_review(self.ledger, "doi:10.1/abc", "keep", "摘要：与小球藻相关")
        self.assertFalse(r2["recorded"])
        self.assertTrue(r2["duplicate"])
        self.assertEqual(len(self.ledger.read_text(encoding="utf-8").splitlines()), 1)

    def test_validation(self):
        for kw in ({"ident": "", "decision": "keep", "reason": "x"},
                   {"ident": "10.1/a", "decision": "maybe", "reason": "x"},
                   {"ident": "10.1/a", "decision": "keep", "reason": ""}):
            with self.assertRaises(ValueError):
                dw_review.record_review(self.ledger, **kw)
        self.assertFalse(self.ledger.exists())

    def test_proposals_need_three_distinct_items(self):
        # 同一篇刷 3 次不得生成候选规则
        for _ in range(3):
            dw_review.record_review(self.ledger, "10.1/SAME", "skip", "跑题：非微藻", "A")
        s = dw_review.summarize(self.ledger)
        self.assertEqual(s["proposals"], {})

        # 补足到 3 篇不同文献才生成
        dw_review.record_review(self.ledger, "10.1/B", "skip", "跑题：非微藻：综述", "B")
        dw_review.record_review(self.ledger, "10.1/C", "skip", "跑题：非微藻：临床", "C")
        s = dw_review.summarize(self.ledger)
        # 按中文冒号前的原因类别聚合（与 quality_gate.propose_rules 同口径）
        self.assertIn("跑题", s["proposals"])
        self.assertEqual(s["proposals"]["跑题"]["distinct_items"], 3)
        self.assertEqual(s["by_decision"]["skip"], 3)


if __name__ == "__main__":
    unittest.main()
