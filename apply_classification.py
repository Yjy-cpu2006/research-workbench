"""按分类方法 v1.0 执行文献库整理（去重 + 分类 + 清理）。
- 全量备份已完成：D:\\_backup_20261222_tasks_20261222_010051
- 删除走系统回收站（send2trash），分批 ≤10 件
- 每阶段动态扫描当前路径，避免路径漂移
- 先 --dry-run 看计划，确认后 --apply 执行
"""
import re, json, shutil, argparse
from pathlib import Path
from collections import defaultdict
from send2trash import send2trash

import workbench_paths as wp

# 路径统一取自 workbench_paths（config.json meta.bases），不再硬编码
LIB = wp.DEST_ROOT
REVIEW = wp.STATE_DIR / "quarantine_review_2026-12-21.json"
LOG = wp.STATE_DIR / "classification_apply_2026-12-22.json"
ISO_TOP = LIB / "_隔离待核"

ANCHORS = {
    "小球藻与微藻": ["chlorella","小球藻","microalgae","微藻","algae","algal","cyanobacteria","蓝藻","spirulina","arthrospira","oleaginous","scenedesmus","desmodesmus","tetraselmis","phaeodactylum"],
    "合成生物学": ["synthetic biology","合成生物学","metabolic engineering","代谢工程","chassis","cell factory","genome editing","gene circuit","crispr","biobricks","systems biology","directed evolution","pathway engineering"],
    "微生物与生化药学": ["fermentation","发酵","natural product","天然产物","biosynthesis","biotransformation","antibiotic","抗生素","probiotic","益生菌","gut microbiota","gut microbiome","肠道菌群","actinomycete","streptomyces","bifidobacterium","lactobacillus","secondary metabolite","microbial fermentation","bioprocess","nattokinase","bacillus","fermented","antimicrobial peptide","drug resistance","bioreactor","microbial community","metagenomic","fibrinolytic"],
    "生物制药": ["biopharmaceutical","生物制药","drug delivery","药物递送","pharmacokinetic","pharmacodynamic","药代","antibody","抗体","vaccine","疫苗","recombinant protein","car-t","cell therapy","nanocarrier","therapeutic protein","biomanufactur","insulin","cell culture","cho cell","rp-hplc","hplc","stability-indicating","chromatographic","method validation","dosage form","perfusion","process development","exothermic","reaction enthalp"],
    "生物学": ["molecular biology","分子生物学","gene regulation","基因调控","protein structure","蛋白结构","cell biology","epigenetic","chromatin","non-coding rna","transcriptome","signal transduction"],
}
PRIORITY = ["小球藻与微藻","合成生物学","微生物与生化药学","生物制药","生物学"]

def classify(title, body=""):
    """标题优先：标题命中锚点即以标题判定，避免摘要里的泛词误判方向。"""
    for scope in ((title or "").lower(), ((title or "") + " " + (body or "")).lower()):
        for d in PRIORITY:
            for w in ANCHORS[d]:
                if w in scope:
                    return d, w
    return "其他", ""

def read_field(txt, name):
    # [ \t] 而非 \s：\s 会越过换行，把空字段的「下一行」误读成字段值，
    # 导致「主题方向为空」的卡片被当成已有方向、补字段阶段整段跳过
    m = re.search(rf"^- {re.escape(name)}：[ \t]*(.+)$", txt, re.M)
    return m.group(1).strip() if m else ""

def norm_title(t): return re.sub(r"[^a-z0-9]", "", t.lower())

def cards():
    """元数据卡片（排除 .fulltext.md 全文文本与各报告 HTML）。"""
    out = []
    for p in LIB.rglob("*.md"):
        if p.name.endswith(".fulltext.md") or p.name.startswith(("待办","文献库分类","采集归档","隔离复核")):
            continue
        try: txt = p.read_text(encoding="utf-8")
        except Exception: continue
        m = re.search(r"^#\s+(.+)$", txt, re.M)
        title = m.group(1).strip() if m else (p.stem[6:] if p.stem.startswith("20") else p.stem)
        out.append({"p":p, "txt":txt, "title":title, "topic":read_field(txt,"主题方向"),
                    "year":read_field(txt,"年份"), "doi":read_field(txt,"DOI")})
    return out

def log_batch(label, items, apply):
    """按 ≤10 件一批处理并打印，返回实际执行项。"""
    done = []
    for i in range(0, len(items), 10):
        batch = items[i:i+10]
        print(f"  [{label}] 第 {i//10+1} 批 {len(batch)} 件")
        for item in batch:
            if apply:
                item["fn"]()
            done.append(item["label"])
    return done

def dry_plan(apply=False):
    result = defaultdict(list)

    # D 补方向字段（最先，路径未变）；同时给卡片打内存标记避免重复
    print("\n=== D 补方向字段（主题方向为空）===")
    todo = []
    for c in cards():
        if not c["topic"]:
            d, w = classify(c["title"], c["txt"][:2000])
            def mk(_p=c["p"], _d=d):
                def fn():
                    t = _p.read_text(encoding="utf-8")
                    if re.search(r"^- 主题方向：", t, re.M):
                        t = re.sub(r"^- 主题方向：.*$", f"- 主题方向：{_d}", t, flags=re.M)
                    else:
                        t = t.replace("\n## 下载链接", f"\n- 主题方向：{_d}\n\n## 下载链接", 1)
                    _p.write_text(t, encoding="utf-8")
                return fn
            todo.append({"label": f"{c['p'].relative_to(LIB).as_posix()} → {d}", "fn": mk()})
    print(f"  共 {len(todo)} 篇")
    result["D_补方向字段"] = log_batch("D", todo, apply)

    # A 去重：顶层两批次间标题归一化重复，保留摘要更全者，其余送回收站
    print("\n=== A 去重（跨批次重复）===")
    batches = defaultdict(list)
    for d in sorted(ISO_TOP.iterdir()) if ISO_TOP.exists() else []:
        if d.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", d.name):
            batches[d.name] = [c for c in cards() if c["p"].parent.name == d.name and ISO_TOP in c["p"].parents]
    seen = {}
    victims = []
    for bname in sorted(batches):
        for c in batches[bname]:
            k = norm_title(c["title"])
            if k in seen:
                keep = seen[k]
                victim = c if len(c["txt"]) <= len(keep["txt"]) else keep
                def mk(p=victim["p"]):
                    def fn(): send2trash(str(p))
                    return fn
                victims.append({"label": f"删(victim) {victim['p'].relative_to(LIB).as_posix()} | 保留 {keep['p'].relative_to(LIB).as_posix()}", "fn": mk()})
                if victim is keep: seen[k] = c
            else:
                seen[k] = c
    print(f"  共 {len(victims)} 篇重复副本")
    result["A_去重"] = log_batch("A", victims, apply)

    # B 移回：复核判「通过」的 10 篇 → 年份/方向
    print("\n=== B 移回（复核通过 10 篇）===")
    review = json.loads(REVIEW.read_text(encoding="utf-8"))
    pass_files = sorted({x["file"] for x in review if x["new"] == "通过"})
    moves = []
    for f in pass_files:
        hits = [c for c in cards() if c["p"].name == f or c["p"].name.startswith(f[:-3])]
        c = hits[0] if hits else None
        if not c or not c["p"].exists():
            print(f"  ! 缺失: {f[:60]}"); continue
        year = c["year"] if re.match(r"^\d{4}$", c["year"] or "") else "2026"
        d, w = classify(c["title"], c["txt"][:2000])
        dst = LIB / year / d / c["p"].name
        def mk(s=c["p"], t=dst):
            def fn():
                t.parent.mkdir(parents=True, exist_ok=True)
                pdf = s.with_suffix(".pdf")
                shutil.move(str(s), str(t))
                if pdf.exists(): shutil.move(str(pdf), str(t.with_suffix(".pdf")))
            return fn
        moves.append({"label": f"{c['p'].relative_to(LIB).as_posix()} → {year}/{d}/ [{w}]", "fn": mk()})
    print(f"  共 {len(moves)} 篇")
    result["B_移回"] = log_batch("B", moves, apply)

    # C 合并隔离：顶层按日期批次 → 统一入口（幸存者；已移回/已删的不再处理）
    print("\n=== C 合并隔离（顶层批次 → 统一入口）===")
    merge = []
    for d in sorted(ISO_TOP.iterdir()) if ISO_TOP.exists() else []:
        if d.is_dir() and re.match(r"^\d{4}-\d{2}-\d{2}$", d.name):
            for p in d.glob("*.md"):
                def mk(p=p):
                    def fn():
                        dst = ISO_TOP / p.name
                        pdf = p.with_suffix(".pdf")
                        shutil.move(str(p), str(dst))
                        if pdf.exists(): shutil.move(str(pdf), str(dst.with_suffix(".pdf")))
                    return fn
                merge.append({"label": f"{p.relative_to(LIB).as_posix()} → _隔离待核/", "fn": mk()})
    print(f"  共 {len(merge)} 篇")
    result["C_合并隔离"] = log_batch("C", merge, apply)

    # F 删除：跑题 5 篇（统一隔离区）+ 2027 误标 6 个
    print("\n=== F 清理（跑题 + 年份误标，走回收站）===")
    dels = []
    off_files = {x["file"] for x in review if x["new"] == "明确跑题"}
    for f in sorted(off_files):
        # 跑题篇目此时应已在统一隔离区（C 合并后）；按文件名前缀匹配，不依赖父目录
        hits = [c for c in cards() if c["p"].name == f[:-3] or c["p"].name.startswith(f[:-3])]
        for c in hits[:1]:  # 每篇只删一份（其余重复已在 A 去重）
            def mk(p=c["p"]):
                def fn(): send2trash(str(p))
                return fn
            dels.append({"label": f"删跑题 {c['p'].relative_to(LIB).as_posix()}", "fn": mk()})
    for p in LIB.rglob("2027_*.md"):
        def mk(p=p):
            def fn(): send2trash(str(p))
            return fn
        dels.append({"label": f"删年份误标 {p.relative_to(LIB).as_posix()}", "fn": mk()})
    print(f"  共 {len(dels)} 个")
    result["F_清理"] = log_batch("F", dels, apply)

    # E 修全文标记（正文目录无同名 PDF）→ _仅元数据无PDF/（最后，避免与 F 冲突）
    print("\n=== E 修全文标记（无 PDF）===")
    fix = []
    for c in cards():
        p = c["p"]
        if "_仅元数据无PDF" in p.as_posix() or "_隔离待核" in p.as_posix():
            continue
        if not p.with_suffix(".pdf").exists():
            parts = p.relative_to(LIB).parts
            if len(parts) >= 2:
                dst = LIB / parts[0] / parts[1] / "_仅元数据无PDF" / p.name
                def mk(s=p, t=dst):
                    def fn():
                        t.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(s), str(t))
                    return fn
                fix.append({"label": f"{p.relative_to(LIB).as_posix()} → _仅元数据无PDF/", "fn": mk()})
    print(f"  共 {len(fix)} 篇")
    result["E_修全文标记"] = log_batch("E", fix, apply)

    return result

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    res = dry_plan(apply=a.apply)
    if a.apply:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        LOG.write_text(json.dumps({k: v for k, v in res.items()}, ensure_ascii=False, indent=2), encoding="utf-8")
        print("\n执行完成，日志:", LOG)
    else:
        print("\n以上为 dry-run 计划，未执行任何改动。")
