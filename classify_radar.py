# -*- coding: utf-8 -*-
"""把 Zotero 文献雷达(collectionID=3)下 85 篇按 9 个细分方向归类。
默认只读试算；--apply 才写库。写库前需另行备份 zotero.sqlite。"""
import sqlite3, shutil, tempfile, sys
from pathlib import Path
from collections import Counter

# 本脚本自身不删文件；保留导入是给 test_cleanup_tools 的安全网打桩用
# （NoTrashMixin 对 classify_radar / apply_classification 都 patch send2trash）
from send2trash import send2trash  # noqa: F401

import workbench_paths as wp

SRC = wp.ZOTERO_DATA / "zotero.sqlite"   # config.json meta.bases.zotero_sw → Zoterodates
APPLY = "--apply" in sys.argv

# 9 个细分方向 -> Zotero collectionID
SUB_COLL = {
    "小球藻-环境修复": 247,
    "小球藻-高值产物": 248,
    "小球藻-培养与机理": 249,
    "微藻-其他": 250,
    "药物递送与细胞治疗": 251,
    "AI与计算药学": 252,
    "蛋白与酶工程": 253,
    "微生物组与天然产物": 254,
    "其他": 255,
}

CHLORELLA = ["小球藻", "chlorella", "普通小球藻"]
MICROALGAE = ["microalgae", "micro-algae", "cyanobacteria", "spirulina", "arthrospira",
              "diatom", "phaeodactylum", "scenedesmus", "algal", "蓝藻", "微藻", "螺旋藻", "硅藻", "藻"]
ENV_FIX = ["降解", "去除", "毒性", "废水", "重金属", "抗性", "污染", "修复", "6ppdq", "铜", "锌",
           "土壤", "抗生素", "degradation", "removal", "toxic", "resistance", "remediation",
           "wastewater", "heavy metal", "contamin", "biosorption", "accumulation"]
HIGH_VALUE = ["蛋白", "脂质", "色素", "多糖", "冰淇淋", "食品", "营养", "提取", "加工", "产物",
              "protein", "lipid", "pigment", "polysaccharide", "ice cream", "food", "nutraceutical",
              "value-added", "phytochemical", "antioxidant"]
CULTURE = ["培养", "生长", "光合", "共培养", "机理", "响应", "动力学", "自组织", "crispr", "基因编辑",
           "culture", "cultivation", "growth", "photosynthesis", "mechanism", "response", "kinetics",
           "self-organization", "metabolic pathway"]
AI = ["artificial intelligence", "machine learning", "deep learning", "deep generative", "generative model", "neural", "modeling", "modelling",
      "optimization", "bayesian", "ordinary differential", " ode ", "simulation", "computational",
      "in silico", "network pharmacology", "ontology", "prediction", "predict", "automation", "robot",
      "algorithm", "digital", "multi-fidelity", "artificial", "人工智能", "机器学习", "深度学习", "建模",
      "模型", "优化", "计算", "预测", "网络药理", "自动化", "机器人", "算法", "数据集", "dataset"]
DELIVERY = ["drug delivery", "delivery", "liposome", "nanocarrier", "nanoparticle", "nanocochleate",
            "cell therapy", "microarray", "patch", "hydrogel", "bioavailability", "pharmacokinetic",
            "therapeutic", "targeting", "缓释", "递送", "纳米", "脂质体", "微针", "贴片", "水凝胶",
            "细胞治疗", "生物利用度", "药代", "制剂", "控释"]
PROTEIN = ["protein structure", "enzyme", "peptide", "antibody", "protein", "酶", "多肽", "蛋白", "抗体",
           "glycosylation", "peptidoglycan"]
MICROBIOME = ["microbiome", "microbiota", "probiotic", "gut", "natural product", "antibiotic",
              "fermentation", "fermented", "actinomycete", "streptomyces", "bacillus", "lactobacillus",
              "limosilactobacillus", "coprococcus", "microbe", "biosynthesis", "synthesis", "metabolic engineering",
              "微生物组", "益生菌", "肠道", "天然产物", "抗生素", "发酵", "放线菌", "链霉菌", "芽孢杆菌", "乳酸菌"]


def hit(text, words):
    return next((w for w in words if w in text), None)


def classify_sub(title, abstract):
    t = (title or "").lower()
    full = ((title or "") + " " + (abstract or "")).lower()
    # 小球藻/微藻：只在标题判定，避免摘要蹭词误归（microplastics、chlorophyll sensor 等）
    if hit(t, CHLORELLA):
        for name, words in (("小球藻-环境修复", ENV_FIX), ("小球藻-高值产物", HIGH_VALUE), ("小球藻-培养与机理", CULTURE)):
            w = hit(t, words)
            if w:
                return name, w
        return "小球藻-培养与机理", "小球藻(兜底)"
    w = hit(t, MICROALGAE)
    if w:
        return "微藻-其他", w
    # 其余方向：标题全词优先；若标题命中 delivery 则优先药物递送（避免摘要 modeling 抢走）
    for scope in (t, full):
        for name, words in (("药物递送与细胞治疗", DELIVERY), ("AI与计算药学", AI),
                            ("蛋白与酶工程", PROTEIN), ("微生物组与天然产物", MICROBIOME)):
            w = hit(scope, words)
            if w:
                return name, w
    return "其他", ""


def main():
    tmp = Path(tempfile.gettempdir()) / "zotero_classify_radar.sqlite"
    shutil.copy2(SRC, tmp)
    con = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
    cur = con.cursor()
    ids = [r[0] for r in cur.execute("SELECT DISTINCT itemID FROM collectionItems WHERE collectionID=3")]
    fmap = {r[1]: r[0] for r in cur.execute("SELECT fieldID,fieldName FROM fields")}

    def fv(iid, name):
        fid = fmap.get(name)
        if not fid:
            return ""
        r = cur.execute("SELECT v.value FROM itemData d JOIN itemDataValues v ON d.valueID=v.valueID WHERE d.itemID=? AND d.fieldID=?", (iid, fid)).fetchone()
        return r[0] if r else ""

    plan = []
    for iid in ids:
        title = fv(iid, "title")
        abstract = fv(iid, "abstractNote")
        d, w = classify_sub(title, abstract)
        plan.append({"itemID": iid, "title": title, "dir": d, "word": w, "doi": fv(iid, "DOI")})
    con.close()

    dist = Counter(p["dir"] for p in plan)
    print("=== 归类分布 ===")
    for d in SUB_COLL:
        print(f"  {d}: {dist.get(d,0)}")
    print(f"  合计: {len(plan)}")
    print()
    print("=== 逐篇（其他类单独列出供核对）===")
    for p in plan:
        if p["dir"] == "其他":
            print(f"  [其他] {p['itemID']} {p['title'][:78]}")
    print()
    print("=== 各类样例（前3）===")
    for d in SUB_COLL:
        sample = [p for p in plan if p["dir"] == d][:3]
        if sample:
            print(f"  {d}:")
            for p in sample:
                print(f"    - {p['title'][:65]}  ← {p['word']}")

    if APPLY:
        # 备份原库
        bak = SRC.parent / f"zotero.sqlite.bak_radar_{__import__('datetime').datetime.now():%Y%m%d_%H%M%S}"
        shutil.copy2(SRC, bak)
        print(f"\n备份: {bak}")
        # 写库：加入细分方向分类（保留文献雷达父分类归属，不移除）
        con2 = sqlite3.connect(str(SRC))
        c2 = con2.cursor()
        n = 0
        for p in plan:
            cid = SUB_COLL[p["dir"]]
            exists = c2.execute("SELECT 1 FROM collectionItems WHERE collectionID=? AND itemID=?", (cid, p["itemID"])).fetchone()
            if not exists:
                c2.execute("INSERT INTO collectionItems (collectionID,itemID,orderIndex) VALUES (?,?,?)",
                           (cid, p["itemID"], 0))
                n += 1
        # 更新分类版本，便于同步识别
        for cid in set(SUB_COLL.values()):
            c2.execute("UPDATE collections SET version=version+1, synced=0 WHERE collectionID=?", (cid,))
        con2.commit()
        con2.close()
        print(f"写入 collectionItems: {n} 条")
    else:
        print("\n[只读试算，未写库]")


if __name__ == "__main__":
    main()
