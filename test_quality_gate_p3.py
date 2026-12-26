# -*- coding: utf-8 -*-
"""test_quality_gate_p3.py —— P3-3 质量关口 12-24 隔离样本离线回放（不联网）。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quality_gate as qg
import harvest_sources as hs

QUERIES = [
    "Chlorella microalgae cultivation", "microalgae bioactive compounds pharmaceutical",
    "microbial fermentation bioprocess", "biopharmaceutical production cell culture",
    "pharmacokinetics drug delivery", "microbial natural products drug discovery",
    "probiotics gut microbiota", "synthetic biology metabolic engineering chassis",
    "microbial biochemical pharmacy biotransformation", "biology molecular biology gene regulation",
]

PHYSICS_TITLES = [
    "A relativistic origin of chirality",
    "Degradation mechanisms of annealed GaAsPBi films grown by molecular beam epitaxy",
    "Fourth-order quantum master equation for ab initio relaxation of metastable molecular spins",
    "Hadronic cosmic-ray interactions in molecular clouds: gamma-ray, neutrino, and secondary particle fluxes",
    "Symplectic Kernel Polynomial Method for Large Polaritonic Systems",
]

BIO_AI_TITLES = [
    "Machine Learning and Bioactive Compound Detection: A Current Insight",
]


class TestQualityGateP3(unittest.TestCase):
    def test_physics_titles_now_offtopic(self):
        for t in PHYSICS_TITLES:
            p = {"title": t, "abstract": "", "doi": "10.1000/test"}
            st, reason = qg.check(p, QUERIES, 3)
            self.assertIs(st, False, f"{t} -> {st} ({reason})")

    def test_bio_ai_review_not_offtopic(self):
        t = BIO_AI_TITLES[0]
        p = {"title": t, "abstract": "This review examines machine learning for bioactive compound discovery and drug discovery.",
             "doi": "10.1002/fft2.70402"}
        st, reason = qg.check(p, QUERIES, 3)
        self.assertIsNot(st, False, f"{t} -> {st} ({reason})")

    def test_hard_gate_specificity(self):
        self.assertFalse(hs.hard_gate_ok("molecular chirality in vacuum"))
        self.assertTrue(hs.hard_gate_ok("Molecular mechanisms of Chlorella cultivation"))

    # ---- 2026-12-25 回放审计发现的词表覆盖缺口（回归防护）----

    def test_q001_mass_spec_metabolite_not_offtopic(self):
        """质谱代谢物结构注释：药学分析核心，不应被判明确跑题。"""
        p = {"title": "A four-branch contrastive learning framework for metabolite "
                      "identification from tandem mass spectra",
             "abstract": "Assigning chemical structures to metabolites measured by tandem "
                         "mass spectrometry (MS/MS) is essential for drug discovery from natural "
                         "samples, clinical biomarker identification, and the mapping of "
                         "biochemical pathways. Structure annotation remains difficult because a "
                         "single molecular formula can correspond to hundreds of isomeric candidates.",
             "doi": "10.1000/q001"}
        st, reason = qg.check(p, QUERIES, 3)
        self.assertIsNot(st, False, f"Q001 -> {st} ({reason})")

    def test_q021_topological_laplacian_drug_discovery_title_anchor(self):
        """标题含 Drug Discovery → 视为药学核心对象，不判跑题。"""
        p = {"title": "Multiparameter Persistent Topological Laplacians for Drug Discovery",
             "abstract": "Drug discovery benefits from computational methods that connect molecular "
                         "structure with target binding, biological activity, and safety-related "
                         "properties to support compound screening and prioritization.",
             "doi": "10.1000/q021"}
        st, reason = qg.check(p, QUERIES, 3)
        self.assertIsNot(st, False, f"Q021 -> {st} ({reason})")

    def test_q036_benchmark_paper_not_promoted_to_pass(self):
        """生物 AI 基准榜单方法学论文：摘要枚举 drug discovery 不足以升为「通过」，
        应留在「边界待核」而非静默入库。"""
        p = {"title": "Experimental design and scoring shape model rankings across biological "
                      "AI benchmarks",
             "abstract": "Leaderboards guide the choice of AI models in biology, yet the reliability "
                         "of their rankings has not been examined across the field. We analyze 16 "
                         "configurations of six benchmarks spanning protein fitness and structure, "
                         "single-cell analysis, genomics, pathology and drug discovery.",
             "doi": "10.1000/q036"}
        st, reason = qg.check(p, QUERIES, 3)
        self.assertEqual(st, "borderline", f"Q036 -> {st} ({reason})")

    def test_q023_cell_proliferation_not_offtopic(self):
        """表皮/毛囊细胞增殖：生物学机制词，不应再被「硬门槛/跑题信号」挡掉。

        注意：本用例的查询集不含 "epidermal" 等词，相关性层可能先判不足——
        这里只断言「否决原因不是词表缺口」，相关性判定由 harvest 的相关性
        过滤层负责，与质量关口是两道独立闸门。
        """
        p = {"title": "NBL1 suppresses the proliferation of epidermal and dermal cells "
                      "during the hair cycle.",
             "abstract": "During the mouse hair cycle, the dermis and epidermis undergo synchronous "
                         "growth, with the thickness of the dermis matching the length of the hair "
                         "follicles. We used RNA-seq to profile secretory protein expression in "
                         "mouse skin cells at different growth phases.",
             "doi": "10.1000/q023"}
        st, reason = qg.check(p, QUERIES, 3)
        self.assertNotIn("硬门槛", reason, f"Q023 不应因词表缺口被拒 -> {st} ({reason})")
        self.assertNotIn("跑题学科信号", reason, f"Q023 不应被判跑题 -> {st} ({reason})")
        # 硬门槛层必须能识别该方向（方向归属正确）
        self.assertTrue(hs.hard_gate_ok(p["title"] + " " + p["abstract"]),
                        "Q023 应能命中生物学方向硬门槛")

    def test_physics_still_offtopic_after_wordlist_change(self):
        """补词后物理/天文类跑题信号不能被稀释。"""
        for t in PHYSICS_TITLES:
            p = {"title": t, "abstract": "", "doi": "10.1000/test"}
            st, reason = qg.check(p, QUERIES, 3)
            self.assertIs(st, False, f"{t} -> {st} ({reason})")


if __name__ == "__main__":
    unittest.main()
