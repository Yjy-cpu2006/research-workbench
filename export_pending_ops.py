"""只读扫描文献库，按分类方法 v1.0 导出逐条待办清单（HTML，可打印 A4）。
不移动/删除/修改任何文献文件，仅生成本清单。
"""
import os, re, json, html, glob, datetime
from pathlib import Path
from collections import defaultdict

LIB = Path(r"D:\OneDrive\Desktop\Workbuddy每日文献")
OUT = LIB / "待办操作逐条清单_2026-12-22.html"
REVIEW = Path(r"D:\科研工作台\tasks_state\quarantine_review_2026-12-21.json")

DIRECTIONS = ["小球藻与微藻", "合成生物学", "微生物与生化药学", "生物制药", "生物学", "其他"]

def esc(s): return html.escape(str(s))

def rel(p):
    try: return str(p.relative_to(LIB))
    except Exception: return str(p)

def read_field(text, name):
    m = re.search(rf"^- {re.escape(name)}：\s*(.+)$", text, re.M)
    return m.group(1).strip() if m else ""

# ---------- 扫描全库卡片 ----------
cards = []
for p in LIB.rglob("*.md"):
    if p.name.startswith("待办") or p.name.startswith("文献库分类"):
        continue
    try: txt = p.read_text(encoding="utf-8")
    except Exception: continue
    cards.append({
        "path": p,
        "rel": rel(p),
        "title": read_field(txt, "标题") or (p.stem[6:] if p.stem.startswith("20") else p.stem),
        "topic": read_field(txt, "主题方向"),
        "doi": read_field(txt, "DOI"),
        "year": read_field(txt, "年份"),
        "dir": p.parent.name,
        "parent": p.parent.relative_to(LIB).as_posix(),
        "txt": txt,
    })

# ---------- 判定数据 ----------
# 用 JSON 的 file 字段（文件名）精确定位——卡片文件名被截断到 90 字符，
# 完整标题匹配会失效；file 字段是生成复核清单时的真实文件名，可靠。
review = json.loads(REVIEW.read_text(encoding="utf-8"))
pass_files = {x["file"] for x in review if x["new"] == "通过"}
offtopic_files = {x["file"] for x in review if x["new"] == "明确跑题"}

# 顶层隔离区（按日期分批）
iso_top = LIB / "_隔离待核"
iso_by_date = defaultdict(list)
for d in sorted(iso_top.iterdir()) if iso_top.exists() else []:
    if d.is_dir():
        for f in d.glob("*.md"):
            iso_by_date[d.name].append(f)
iso_files = [f for v in iso_by_date.values() for f in v]

# 年份目录下的隔离
iso_year = []
for y in ["2024", "2025", "2026", "2027"]:
    d = LIB / y / "_隔离待核"
    if d.exists():
        iso_year += list(d.glob("*.md"))

# 标题归一化去重（隔离区两批次之间）
def norm(t): return re.sub(r"[^a-z0-9]", "", t.lower())
iso_seen = {}
iso_dups = []
for f in iso_files:
    t = f.stem
    k = norm(t)
    if k in iso_seen:
        iso_dups.append((f, iso_seen[k]))
    else:
        iso_seen[k] = f

# ---------- 五类待办 ----------
# 1 移回：复核判"通过"的隔离文献——按 JSON 的 file 列表逐条列（10 篇），
# 每个 file 取隔离区里的一份代表；重复副本归到待办②去重。
iso_cards = [c for c in cards if "_隔离待核" in c["parent"]]
def pick_one(fname):
    hits = [c for c in iso_cards if c["path"].name == fname
            or c["path"].name.startswith(fname[:-3])]
    return hits[0] if hits else None
move_back = []
for f in sorted(pass_files):
    c = pick_one(f)
    if c:
        c = dict(c)
        c["dup_count"] = sum(1 for x in iso_cards if x["path"].name == f
                             or x["path"].name.startswith(f[:-3])) - 1
        move_back.append(c)

# 2 合并隔离区：顶层按日期分批 → 统一入口；含重复
merge_iso = iso_files
iso_dup_list = iso_dups

# 3 补齐方向字段：主题方向为空
no_topic = [c for c in cards if not c["topic"] or c["topic"] in ("其他", "") and c["dir"] != "其他"]

# 4 修正全文标记：正文目录（非隔离、非仅元数据）但同名 PDF 不存在
no_pdf = []
for c in cards:
    if "_隔离待核" in c["parent"] or "_仅元数据无PDF" in c["parent"]:
        continue
    pdf = c["path"].with_suffix(".pdf")
    stem_pdf = c["path"].parent / (c["path"].stem + ".pdf")
    if not pdf.exists() and not stem_pdf.exists():
        # 检查 原文件 字段是否在库内别处有 PDF
        no_pdf.append(c)

# 5 清理：明确跑题（按 JSON file 列表逐条，5 篇）+ 年份异常（2027）
offtopic = []
for f in sorted(offtopic_files):
    c = pick_one(f)
    if c:
        c = dict(c)
        c["dup_count"] = sum(1 for x in iso_cards if x["path"].name == f
                             or x["path"].name.startswith(f[:-3])) - 1
        offtopic.append(c)
# 2027 目录卡片无「年份」字段，按文件名前缀 2027_ 判定；按文件名去重
_seen_2027 = set()
bad_year = []
for c in cards:
    if c["path"].name.startswith("2027_") and c["path"].name not in _seen_2027:
        _seen_2027.add(c["path"].name)
        bad_year.append(c)

# ---------- 生成 HTML ----------
def table(rows, cols):
    if not rows: return '<p class="muted">（无）</p>'
    h = "<tr>" + "".join(f"<th>{esc(c[0])}</th>" for c in cols) + "</tr>"
    body = ""
    for r in rows:
        body += "<tr>" + "".join(f"<td>{esc(c[1](r))}</td>" for c in cols) + "</tr>"
    return f"<table>{h}{body}</table>"

parts = ["""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>待办操作逐条清单 2026-12-22</title>
<style>
@page{size:A4;margin:14mm}
*{box-sizing:border-box}
body{margin:0;background:#f6f8fb;color:#1b2431;font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:13px;line-height:1.6}
.wrap{max-width:1080px;margin:0 auto;padding:28px 24px 60px}
h1{font-size:23px;margin:0 0 6px}h2{font-size:17px;margin:30px 0 8px;padding-left:10px;border-left:4px solid #2563eb}
.sub{color:#64748b;margin:0 0 18px}
table{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e2e8f0;margin:10px 0;font-size:12px}
th,td{padding:6px 9px;text-align:left;border-bottom:1px solid #eef2f7;vertical-align:top;word-break:break-word}
th{background:#f1f5fb;font-weight:600}
tr:nth-child(even) td{background:#fafcff}
code{background:#eef1f7;padding:1px 5px;border-radius:4px;font-size:11px;color:#1f3a68}
.note{background:#effaf7;border:1px solid #c8ede4;color:#0f766e;border-radius:9px;padding:11px 15px;margin:14px 0}
.warn{background:#fff8ea;border:1px solid #f6d9a8;color:#b45309;border-radius:9px;padding:11px 15px;margin:14px 0}
.muted{color:#64748b}
@media print{body{background:#fff}.wrap{max-width:none;padding:0}table,.note,.warn{page-break-inside:avoid}h2{page-break-after:avoid}}
</style></head><body><div class="wrap">
<h1>待办操作逐条清单</h1>
<p class="sub">生成时间 2026-12-22 · 依据《文献库分类方法 v1.0 与应用报告》· 只读扫描，<b>未移动/删除任何文件</b></p>
<div class="note"><b>执行原则：</b>清单已逐条列出具体文件。你逐条核对授权后，我先全量备份（已完成：<code>D:\\_backup_20261222_tasks_20261222_010051</code>），再每批 ≤10 件、走回收站执行；删除类操作可恢复。</div>
"""]

parts.append(f'<h2>① 移回正库（复核判「通过」的隔离文献，共 {len(move_back)} 篇）</h2>')
parts.append(table(move_back, [
    ("#", lambda c, i=[0]: (i.__setitem__(0, i[0]+1), i[0])[1]),
    ("标题", lambda c: c["title"][:90]),
    ("当前位置", lambda c: c["rel"]),
    ("重复副本", lambda c: f"另有 {c['dup_count']} 份（见②去重）" if c.get("dup_count") else "—"),
    ("DOI", lambda c: c["doi"]),
]))

parts.append(f'<h2>② 合并隔离区（取消按日期分批，统一入口；共 {len(merge_iso)} 篇，重复 {len(iso_dup_list)} 篇）</h2>')
parts.append('<p class="muted">顶层按日期目录：' + "、".join(f"{k} {len(v)}篇" for k,v in iso_by_date.items()) + '</p>')
parts.append(table(merge_iso, [
    ("#", lambda c, i=[0]: (i.__setitem__(0, i[0]+1), i[0])[1]),
    ("文件名", lambda c: c.name[:95]),
    ("来源批次", lambda c: c.parent.name),
    ("建议动作", lambda c: "去重合并（保留一份）" if any(c==a for a,b in iso_dup_list) else "移入统一隔离入口"),
]))

parts.append(f'<h2>③ 补齐方向字段（主题方向为空，共 {len(no_topic)} 篇）</h2>')
parts.append(table(no_topic, [
    ("#", lambda c, i=[0]: (i.__setitem__(0, i[0]+1), i[0])[1]),
    ("标题", lambda c: c["title"][:80]),
    ("当前位置", lambda c: c["rel"]),
    ("建议方向", lambda c: "按标题/摘要锚点判定（见方法 v1.0 §3）"),
]))

parts.append(f'<h2>④ 修正全文标记（正文目录却无同名 PDF，共 {len(no_pdf)} 篇）</h2>')
parts.append(table(no_pdf, [
    ("#", lambda c, i=[0]: (i.__setitem__(0, i[0]+1), i[0])[1]),
    ("标题", lambda c: c["title"][:80]),
    ("当前位置", lambda c: c["rel"]),
    ("建议动作", lambda c: "移入对应方向的 _仅元数据无PDF/"),
]))

parts.append(f'<h2>⑤ 清理（明确跑题 {len(offtopic)} 篇 + 年份异常 2027 {len(bad_year)} 篇）</h2>')
parts.append('<h3>5a 明确跑题（维持隔离）</h3>')
parts.append(table(offtopic, [
    ("#", lambda c, i=[0]: (i.__setitem__(0, i[0]+1), i[0])[1]),
    ("标题", lambda c: c["title"][:90]),
    ("当前位置", lambda c: c["rel"]),
]))
parts.append('<h3>5b 年份异常（2027，待核）</h3>')
parts.append(table(bad_year, [
    ("#", lambda c, i=[0]: (i.__setitem__(0, i[0]+1), i[0])[1]),
    ("标题", lambda c: c["title"][:90]),
    ("当前位置", lambda c: c["rel"]),
    ("DOI", lambda c: c["doi"]),
]))

parts.append(f"""<div class="warn"><b>如实说明：</b>① PDF 版权受限，仅 OA 可合法下载全文，「无 PDF」不等于获取失败；② 「移回 10 篇」沿用 12-21 复核判定，本次未擅自归类；③ 多标签主方向优先级是建议规则，你可调整后我重跑；④ 本清单为只读扫描结果，数字与《分类方法与应用报告》可能有个位数差异（报告基于 442 张卡片，本次全库 {len(cards)} 张含新增）。</div>
<footer>生成脚本：D:\\科研工作台\\export_pending_ops.py · 数据来源：对目标库的只读扫描 · 所有落盘动作待逐条授权后执行。</footer>
</div></body></html>""")

OUT.write_text("\n".join(parts), encoding="utf-8")
print("输出:", OUT)
print("①移回", len(move_back), "②合并", len(merge_iso), "(重复", len(iso_dup_list), ")", "③补字段", len(no_topic), "④修标记", len(no_pdf), "⑤跑题", len(offtopic), "年份异常", len(bad_year))
