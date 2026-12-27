# -*- coding: utf-8 -*-
"""test_quality_gate_review.py —— 人工复核移回逻辑的回归测试（不联网、不碰真实文献库）。

覆盖 2026-12-25 实跑发现的两个缺陷：
  1) 同名卡片重复移回时 replace() 静默覆盖（多天重复隔离同一篇文献）；
  2) 账本写在移动之前，applied/moved_to 记的是移动前的状态（永远 false）。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quality_gate as qg


CARD = """# Test paper title

> ⚠ 质量复核关口隔离（边界待核）：未命中领域特异性锚点词（仅泛化词命中，需人工确认）
> 人工确认后可移回 2026/生物学 目录。

- 作者：A, B
- 发表日期：2026-12-18
- 数据源：arXiv
"""


class TestReviewDecision(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.card = self.tmp / "2026_Test paper title.md"
        self.card.write_text(CARD, encoding="utf-8")
        self.ledger = self.tmp / "ledger.jsonl"
        self.dest = self.tmp / "dest"

    def tearDown(self):
        self._tmp.cleanup()

    def _review(self, apply=True):
        with mock.patch("workbench_paths.DEST_ROOT", self.dest):
            return qg.review_decision(self.card, "move_back", apply=apply,
                                      ledger=self.ledger)

    def test_dry_run_does_not_move_or_write_ledger(self):
        rec = self._review(apply=False)
        self.assertFalse(rec["applied"])
        self.assertTrue(self.card.exists(), "dry-run 不得移动卡片")
        self.assertFalse(self.ledger.exists(), "dry-run 不得写账本")

    def test_apply_moves_card_and_records_true(self):
        rec = self._review(apply=True)
        self.assertTrue(rec["applied"], "apply 后 applied 必须为 True")
        self.assertFalse(self.card.exists(), "卡片应已移出隔离区")
        self.assertTrue((self.dest / "2026" / "生物学" / self.card.name).exists())

    def test_ledger_records_post_move_state(self):
        """账本必须在移动之后写，applied/moved_to 才是真实最终状态。"""
        self._review(apply=True)
        self.assertTrue(self.ledger.exists())
        rec = json.loads(self.ledger.read_text(encoding="utf-8").splitlines()[0])
        self.assertTrue(rec["applied"], "账本 applied 必须为 True")
        self.assertIn("moved_to", rec)
        self.assertEqual(rec["decision"], "move_back")
        self.assertEqual(rec["provenance"], "owner")

    def test_duplicate_same_name_is_deduped_not_overwritten(self):
        """同一篇多天重复隔离：目标已存在且内容一致 → 不静默覆盖，删除重复来源。"""
        target_dir = self.dest / "2026" / "生物学"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / self.card.name
        target.write_text(CARD, encoding="utf-8")
        rec = self._review(apply=True)
        self.assertTrue(rec["applied"])
        self.assertIn("dedup", rec)
        self.assertTrue(target.exists(), "已归档的目标文件不得被删除")
        self.assertFalse(self.card.exists(), "重复来源卡片应被清理")

    def test_duplicate_different_content_keeps_both(self):
        """内容不同 → 保留为带日期后缀副本，绝不静默覆盖。"""
        target_dir = self.dest / "2026" / "生物学"
        target_dir.mkdir(parents=True, exist_ok=True)
        target = target_dir / self.card.name
        target.write_text(CARD + "\n- 不同内容标记\n", encoding="utf-8")
        rec = self._review(apply=True)
        self.assertTrue(rec["applied"])
        self.assertTrue(target.exists(), "既有文件必须保留")
        moved = Path(rec["moved_to"])
        self.assertTrue(moved.exists(), "内容不同的副本应被保留")
        self.assertNotEqual(moved, target)


class TestScanArchive(unittest.TestCase):
    """只读复核：空摘要时用主题方向补判（此前 topic_field 算了但没用上）。"""

    def test_empty_abstract_uses_topic_field(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "2026_a.md").write_text(
                "# Growth and characterization\n- 主题方向：小球藻\n- DOI：10.1/a\n",
                encoding="utf-8")
            (root / "2026_b.md").write_text(
                "# Growth and characterization\n- 主题方向：\n- DOI：10.1/b\n",
                encoding="utf-8")
            bad, total = qg.scan_archive(root)
        self.assertEqual(total, 2)
        names = [Path(b["card"]).name for b in bad]
        self.assertNotIn("2026_a.md", names, "有主题方向的不该因缺摘要被隔离")
        self.assertIn("2026_b.md", names, "主题方向为空的仍按原逻辑复核")


if __name__ == "__main__":
    unittest.main(verbosity=2)
