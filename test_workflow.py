# -*- coding: utf-8 -*-
"""workflow.py 单元测试：阶段定义、门禁计算、备注校验。"""
import unittest

import workflow


class TestDefinition(unittest.TestCase):
    def test_shape(self):
        wf = workflow.workflow_definition()
        self.assertEqual(wf["version"], 1)
        stages = wf["stages"]
        self.assertEqual(len(stages), 18)
        ids = [s["id"] for s in stages]
        self.assertEqual(len(ids), len(set(ids)), "阶段 id 不得重复")
        self.assertEqual(sum(1 for s in stages if s.get("gate")), 2)
        self.assertEqual(sum(1 for s in stages if s["group"] == "xray"), 8)

    def test_gate_requires_reference_known_stages(self):
        for s in workflow.GATE_STAGES:
            self.assertTrue(s["requires"])
            for rid in s["requires"]:
                self.assertIn(rid, workflow.STAGE_NAMES)

    def test_definition_is_copy(self):
        a = workflow.workflow_definition()
        a["stages"].pop()
        b = workflow.workflow_definition()
        self.assertEqual(len(b["stages"]), 18)


class TestProgressAndGates(unittest.TestCase):
    def test_progress_ignores_unknown_keys(self):
        self.assertEqual(workflow.progress({"s1": True, "zz": True, "s2": False}),
                         {"done": 1, "total": 18})
        self.assertEqual(workflow.progress(None), {"done": 0, "total": 18})

    def test_gates_empty_not_ready(self):
        gates = workflow.gate_status({})
        by_id = {g["id"]: g for g in gates}
        self.assertFalse(by_id["g5"]["ready"])
        self.assertFalse(by_id["g8"]["ready"])
        self.assertIn("s1", by_id["g5"]["missing"])
        self.assertEqual(len(by_id["g5"]["missing"]), 12)

    def test_g5_ready_after_main_and_xray(self):
        stages = {sid: True for sid in ("s1", "s2", "s3", "s4",
                                        "x1", "x2", "x3", "x4", "x5", "x6", "x7", "x8")}
        gates = {g["id"]: g for g in workflow.gate_status(stages)}
        self.assertTrue(gates["g5"]["ready"])
        self.assertEqual(gates["g5"]["missing"], [])
        # g8 还缺 g5 / s6 / s7
        self.assertFalse(gates["g8"]["ready"])
        self.assertEqual(gates["g8"]["missing"], ["g5", "s6", "s7"])
        self.assertEqual(gates["g8"]["missing_names"],
                         [workflow.STAGE_NAMES["g5"], workflow.STAGE_NAMES["s6"],
                          workflow.STAGE_NAMES["s7"]])

    def test_all_done_all_ready(self):
        stages = {sid: True for sid in workflow.STAGE_IDS}
        self.assertEqual(workflow.progress(stages), {"done": 18, "total": 18})
        self.assertTrue(all(g["ready"] for g in workflow.gate_status(stages)))

    def test_ticked_gate_without_prereqs_does_not_unlock_next(self):
        # g5 被硬勾上但前置没做：g5 不算满足，g8 也不能把 g5 当已满足
        stages = {"g5": True, "s6": True, "s7": True, "g8": True}
        gates = {g["id"]: g for g in workflow.gate_status(stages)}
        self.assertFalse(gates["g5"]["ready"])
        self.assertFalse(gates["g8"]["ready"])
        self.assertIn("g5", gates["g8"]["missing"])
        self.assertEqual(gates["g8"]["missing"], ["g5"])


class TestNotes(unittest.TestCase):
    def test_clean_valid(self):
        out = workflow.clean_notes({"s1": "  证据 A  ", "x2": ""})
        self.assertEqual(out, {"s1": "证据 A"})

    def test_none_is_empty(self):
        self.assertEqual(workflow.clean_notes(None), {})

    def test_rejects_bad(self):
        with self.assertRaises(ValueError):
            workflow.clean_notes(["s1"])
        with self.assertRaises(ValueError):
            workflow.clean_notes({"nope": "x"})
        with self.assertRaises(ValueError):
            workflow.clean_notes({"s1": 123})
        with self.assertRaises(ValueError):
            workflow.clean_notes({"s1": "x" * 1001})
        with self.assertRaises(ValueError):
            workflow.clean_notes({"s%d" % i: "x" for i in range(1, 42)})

    def test_normalize_tolerant(self):
        raw = {"s1": " ok ", "bad": "x", "s2": 5, "s3": "", "s4": "y" * 2000}
        out = workflow.normalize_notes(raw)
        self.assertEqual(set(out), {"s1", "s4"})
        self.assertEqual(out["s1"], "ok")
        self.assertEqual(len(out["s4"]), 1000)
        self.assertEqual(workflow.normalize_notes("junk"), {})


class HardGateTest(unittest.TestCase):
    """硬门禁 enforce_gates：只拦「新勾」，放行旧数据与取消勾选。"""

    def test_new_check_blocked(self):
        # s1~s4 勾了但 X 光 8 问没做 → 勾 g5 应被拒
        stages = {sid: True for sid in ("s1", "s2", "s3", "s4")}
        new = dict(stages, g5=True)
        with self.assertRaises(ValueError) as cm:
            workflow.enforce_gates(stages, new)
        self.assertIn("X ① 真问题", str(cm.exception))

    def test_new_check_all_prereqs_passes(self):
        all_done = {sid: True for sid in workflow.STAGE_IDS if sid != "g8"}
        workflow.enforce_gates({}, all_done)  # 不抛即通过

    def test_legacy_checked_allowed(self):
        # 旧脏数据：g5 已勾但前置缺失 → 保持原样允许（不 brick）
        legacy = {"g5": True}
        workflow.enforce_gates(legacy, dict(legacy))

    def test_uncheck_always_allowed(self):
        workflow.enforce_gates({"g5": True}, {})

    def test_gate_on_gate_recursion(self):
        # g5 勾了但其前置缺失 → 勾 g8 依赖递归判断，同样被拒
        prev = {"g5": True, "s6": True, "s7": True}
        with self.assertRaises(ValueError):
            workflow.enforce_gates(prev, dict(prev, g8=True))
        # g5 及其全部前置齐全后 g8 可勾
        ok = {sid: True for sid in workflow.STAGE_IDS}
        workflow.enforce_gates({}, ok)


if __name__ == "__main__":
    unittest.main(verbosity=2)
