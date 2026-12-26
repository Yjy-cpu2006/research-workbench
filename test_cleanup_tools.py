# -*- coding: utf-8 -*-
"""会删文件的两个脚本的回归测试（classify_radar / apply_classification）。

这两个脚本都会把文件送进回收站、或直接写 Zotero 的 sqlite，此前没有任何测试。
这里只测纯函数与「干跑不落盘 / 实跑只动该动的」两条安全性质：
所有路径都指向临时目录，send2trash 一律替换成记录器，绝不触碰真实文件。
"""
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import apply_classification as ac
import classify_radar as cr


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _tree_snapshot(root):
    """目录树指纹：相对路径 -> 内容哈希。用于断言「干跑零改动」。"""
    out = {}
    for p in Path(root).rglob("*"):
        if p.is_file():
            out[str(p.relative_to(root))] = _sha(p)
    return out


class NoTrashMixin:
    """兜底：任何用例里 send2trash 都不得触达真实回收站。"""

    def setUp(self):
        self.trash_bin = []
        for mod in (ac, cr):
            p = mock.patch.object(mod, "send2trash",
                                  side_effect=lambda p: self.trash_bin.append(str(p)))
            p.start()
            self.addCleanup(p.stop)


class TestClassifyRadarRules(unittest.TestCase):
    def test_returns_only_known_directions(self):
        for title, abstract in (("", ""), ("Chlorella growth", ""), ("liposome delivery", "modeling"),
                                ("Some Title", "gut microbiota"), ("藻", "")):
            d, _ = cr.classify_sub(title, abstract)
            self.assertIn(d, cr.SUB_COLL)

    def test_chlorella_title_routes_to_subdirection(self):
        self.assertEqual(cr.classify_sub("Chlorella wastewater remediation", "")[0], "小球藻-环境修复")
        self.assertEqual(cr.classify_sub("小球藻蛋白提取", "")[0], "小球藻-高值产物")
        self.assertEqual(cr.classify_sub("Chlorella growth kinetics", "")[0], "小球藻-培养与机理")
        self.assertEqual(cr.classify_sub("Chlorella vulgaris overview", "")[0], "小球藻-培养与机理")

    def test_abstract_words_do_not_pull_chlorella(self):
        """标题不含小球藻时，摘要里的 chlorella 不该把它归到小球藻。"""
        self.assertEqual(cr.classify_sub("Liposome drug delivery", "chlorella was mentioned")[0],
                         "药物递送与细胞治疗")

    def test_other_microalgae_goes_to_microalgae_other(self):
        self.assertEqual(cr.classify_sub("Spirulina biomass", "")[0], "微藻-其他")

    def test_title_wins_over_abstract(self):
        self.assertEqual(cr.classify_sub("Machine learning prediction", "drug delivery")[0], "AI与计算药学")
        self.assertEqual(cr.classify_sub("Drug delivery systems", "machine learning")[0],
                         "药物递送与细胞治疗")

    def test_fallback_is_other(self):
        self.assertEqual(cr.classify_sub("A title about nothing", ""), ("其他", ""))


class TestClassifyRadarMain(NoTrashMixin, unittest.TestCase):
    """main()：默认只读试算；--apply 才写库，且重复执行幂等。"""

    def _make_db(self, path):
        con = sqlite3.connect(path)
        con.executescript("""
            CREATE TABLE collectionItems (collectionID INTEGER, itemID INTEGER, orderIndex INTEGER,
                                          PRIMARY KEY (collectionID, itemID));
            CREATE TABLE fields (fieldID INTEGER, fieldName TEXT);
            CREATE TABLE itemDataValues (valueID INTEGER PRIMARY KEY, value TEXT);
            CREATE TABLE itemData (itemID INTEGER, fieldID INTEGER, valueID INTEGER);
            CREATE TABLE collections (collectionID INTEGER PRIMARY KEY, version INTEGER, synced INTEGER);
            INSERT INTO fields VALUES (1, 'title'), (2, 'abstractNote'), (3, 'DOI');
            INSERT INTO itemDataValues VALUES (1, 'Chlorella wastewater treatment'), (2, 'Liposome drug delivery'),
                                             (3, 'Unknown topic paper'), (4, '10.1/a');
            INSERT INTO itemData VALUES (11, 1, 1), (12, 1, 2), (13, 1, 3), (11, 3, 4);
            INSERT INTO collectionItems VALUES (3, 11, 0), (3, 12, 0), (3, 13, 0);
            INSERT INTO collections VALUES (3, 1, 1);
        """)
        for cid in cr.SUB_COLL.values():
            con.execute("INSERT INTO collections VALUES (?, 0, 1)", (cid,))
        con.commit()
        con.close()

    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="cr_test_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.db = self.tmp / "zotero.sqlite"
        self._make_db(self.db)
        for p in (mock.patch.object(cr, "SRC", self.db),
                  mock.patch.object(cr.tempfile, "gettempdir", return_value=str(self.tmp))):
            p.start()
            self.addCleanup(p.stop)

    def test_default_is_dry_run_and_never_writes(self):
        before = _sha(self.db)
        with contextlib.redirect_stdout(io.StringIO()) as out, mock.patch.object(cr, "APPLY", False):
            cr.main()
        self.assertEqual(_sha(self.db), before, "只读试算不得改动 Zotero 库")
        self.assertIn("未写库", out.getvalue())
        self.assertEqual(self.trash_bin, [])
        # 干跑会先拷一份临时工作副本（设计如此），但真库不得动、不得留写库备份
        leftovers = [p.name for p in self.tmp.iterdir() if p.name.startswith("zotero.sqlite.bak_radar_")]
        self.assertEqual(leftovers, [], "干跑不得产生写库备份")

    def test_apply_writes_expected_rows_once(self):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(cr, "APPLY", True):
            cr.main()
        con = sqlite3.connect(self.db)
        got = {r[0] for r in con.execute("SELECT itemID FROM collectionItems WHERE collectionID=?",
                                         (cr.SUB_COLL["小球藻-环境修复"],))}
        ai = {r[0] for r in con.execute("SELECT itemID FROM collectionItems WHERE collectionID=?",
                                        (cr.SUB_COLL["药物递送与细胞治疗"],))}
        other = {r[0] for r in con.execute("SELECT itemID FROM collectionItems WHERE collectionID=?",
                                           (cr.SUB_COLL["其他"],))}
        parent = con.execute("SELECT COUNT(*) FROM collectionItems WHERE collectionID=3").fetchone()[0]
        con.close()
        self.assertEqual(got, {11})
        self.assertEqual(ai, {12})
        self.assertEqual(other, {13})
        self.assertEqual(parent, 3, "保留文献雷达父分类归属，不移除")
        backups = [p for p in self.tmp.iterdir() if p.name.startswith("zotero.sqlite.bak_radar_")]
        self.assertEqual(len(backups), 1, "写库前必须留一份备份")
        self.assertEqual(self.trash_bin, [])

    def test_apply_is_idempotent(self):
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(cr, "APPLY", True):
            cr.main()
            con = sqlite3.connect(self.db)
            n1 = con.execute("SELECT COUNT(*) FROM collectionItems").fetchone()[0]
            con.close()
            cr.main()
            con = sqlite3.connect(self.db)
            n2 = con.execute("SELECT COUNT(*) FROM collectionItems").fetchone()[0]
            con.close()
        self.assertEqual(n1, n2, "重复执行不得产生重复的 collectionItems")


def _card(title, topic="", year="2026"):
    return "# %s\n- 主题方向：%s\n- 年份：%s\n- DOI：10.1/x\n\n## 下载链接\n- x\n" % (title, topic, year)


class TestApplyClassification(NoTrashMixin, unittest.TestCase):
    """apply_classification：干跑零改动；实跑只删重复副本与跑题篇。"""

    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="ac_test_"))
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.lib = self.tmp / "lib"
        iso = self.lib / "_隔离待核"
        (iso / "2026-01-01").mkdir(parents=True)
        (iso / "2026-01-02").mkdir(parents=True)
        # 同标题两份，一份摘要更长（应保留），一份更短（应进回收站）
        (iso / "2026-01-01" / "2026-01-01 dup.md").write_text(_card("Chlorella growth", "小球藻") + "short", encoding="utf-8")
        (iso / "2026-01-02" / "2026-01-02 dup.md").write_text(
            _card("Chlorella growth", "小球藻") + "long abstract " * 50, encoding="utf-8")
        # 复核通过的一篇（应移回 年份/方向/）
        (iso / "2026-01-01" / "2026-01-01 pass.md").write_text(_card("Liposome drug delivery"), encoding="utf-8")
        # 跑题的一篇（应进回收站）
        (iso / "2026-01-01" / "2026-01-01 off.md").write_text(_card("Stock market trends"), encoding="utf-8")
        self.review = self.tmp / "review.json"
        self.review.write_text(json.dumps([
            {"file": "2026-01-01 pass.md", "new": "通过"},
            {"file": "2026-01-01 off.md", "new": "明确跑题"},
        ]), encoding="utf-8")
        for p in (mock.patch.object(ac, "LIB", self.lib),
                  mock.patch.object(ac, "ISO_TOP", iso),
                  mock.patch.object(ac, "REVIEW", self.review),
                  mock.patch.object(ac, "LOG", self.tmp / "log.json")):
            p.start()
            self.addCleanup(p.stop)

    def test_classify_title_first_and_priority_order(self):
        self.assertEqual(ac.classify("Chlorella", "liposome drug delivery")[0], "小球藻与微藻")
        self.assertEqual(ac.classify("Liposome drug delivery", "chlorella")[0], "生物制药")
        self.assertEqual(ac.classify("Some title", "fermentation of streptomyces")[0], "微生物与生化药学")
        self.assertEqual(ac.classify("Nothing here", ""), ("其他", ""))

    def test_read_field_and_norm_title(self):
        txt = "# T\n- 年份： 2024 \n- DOI：10.1/x\n"
        self.assertEqual(ac.read_field(txt, "年份"), "2024")
        self.assertEqual(ac.read_field(txt, "不存在"), "")
        self.assertEqual(ac.norm_title("A B-c!"), "abc")
        # 回归：空字段不得把下一行误读成值（否则「补方向字段」阶段会整段跳过）
        card = "# T\n- 主题方向：\n- 年份：2026\n"
        self.assertEqual(ac.read_field(card, "主题方向"), "")
        self.assertEqual(ac.read_field(card, "年份"), "2026")
        self.assertEqual(ac.read_field("# T\n- 主题方向：   \n- 年份：2026\n", "主题方向"), "")

    def test_log_batch_batches_of_ten(self):
        calls = []
        items = [{"label": str(i), "fn": (lambda i=i: calls.append(i))} for i in range(23)]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            done = ac.log_batch("X", items, True)
        self.assertEqual(done, [str(i) for i in range(23)])
        self.assertEqual(calls, list(range(23)), "每项的 fn 恰好执行一次")
        self.assertEqual(out.getvalue().count("批"), 3, "23 项分 3 批（≤10 件一批）")

    def test_log_batch_dry_run_executes_nothing(self):
        calls = []
        items = [{"label": "a", "fn": lambda: calls.append(1)}]
        with contextlib.redirect_stdout(io.StringIO()):
            done = ac.log_batch("X", items, False)
        self.assertEqual(done, ["a"], "干跑仍报告将处理的项")
        self.assertEqual(calls, [], "干跑不得执行任何动作")

    def test_dry_run_leaves_disk_untouched(self):
        before = _tree_snapshot(self.lib)
        with contextlib.redirect_stdout(io.StringIO()):
            res = ac.dry_plan(apply=False)
        self.assertEqual(_tree_snapshot(self.lib), before, "干跑不得改动任何文件")
        self.assertEqual(self.trash_bin, [], "干跑不得调用回收站")
        for key in ("A_去重", "B_移回", "F_清理"):
            self.assertIn(key, res)

    def test_card_with_empty_topic_gets_direction_filled(self):
        """回归：空字段被误读成「已有方向」时，这类卡片会被 D 阶段整段跳过。"""
        (self.lib / "2026" / "生物制药").mkdir(parents=True)
        target = self.lib / "2026" / "生物制药" / "2026-01-03 empty.md"
        target.write_text("# Liposome drug delivery\n- 主题方向：\n- 年份：2026\n- DOI：10.1/e\n\n## 下载链接\n- x\n",
                          encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            res = ac.dry_plan(apply=False)
        # 夹具里 pass / off 两张卡也没写主题方向，加上新卡片共 3 篇
        self.assertEqual(len(res["D_补方向字段"]), 3, out.getvalue()[-400:])
        hit = [x for x in res["D_补方向字段"] if "2026-01-03 empty" in x]
        self.assertEqual(len(hit), 1, "空方向卡片必须进入补字段清单")
        self.assertIn("→ 生物制药", hit[0])
        with contextlib.redirect_stdout(io.StringIO()):
            ac.dry_plan(apply=True)
        filled = [p for p in self.lib.rglob("2026-01-03 empty.md")]
        self.assertEqual(len(filled), 1)
        self.assertIn("- 主题方向：生物制药", filled[0].read_text(encoding="utf-8"))

    def test_apply_trashes_only_duplicate_and_off_topic(self):
        with contextlib.redirect_stdout(io.StringIO()):
            ac.dry_plan(apply=True)
        trashed = [Path(p).name for p in self.trash_bin]
        self.assertIn("2026-01-01 dup.md", trashed, "较短的重叠副本应进回收站")
        self.assertIn("2026-01-01 off.md", trashed, "跑题篇应进回收站")
        self.assertNotIn("2026-01-02 dup.md", trashed, "保留摘要更全的那份")
        self.assertNotIn("2026-01-01 pass.md", trashed, "复核通过的不删")
        # 复核通过的先移回 年份/方向/；因旁边没有 PDF，最后 E 阶段再挪进 _仅元数据无PDF/
        moved = list((self.lib / "2026" / "生物制药").rglob("2026-01-01 pass.md"))
        self.assertEqual(len(moved), 1, "复核通过的应移回 2026/生物制药/ 下，实际：%s" % (
            [p.relative_to(self.lib).as_posix() for p in self.lib.rglob("*pass.md")]))
        self.assertIn("_仅元数据无PDF", moved[0].as_posix())
        self.assertTrue(list(self.lib.rglob("2026-01-02 dup.md")), "保留份应仍在库内")
