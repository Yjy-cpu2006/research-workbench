"""只读扫描文献库，按分类方法 v1.0 导出逐条待办清单（HTML，可打印 A4）。
不移动/删除/修改任何文献文件，仅生成本清单。

用法：
    python export_pending_ops.py                       # 用配置里的默认路径
    python export_pending_ops.py --lib <目录> --review <复核json> --out <html>
    from export_pending_ops import build               # 只要 HTML 文本，不落盘

路径来自 workbench_paths（config.json 的 meta.bases / 同名环境变量），不硬编码。
本模块可安全 import：扫描与写文件都只在 build() / main() 里发生。
"""
import argparse
import datetime
import html
import json
import re
from collections import defaultdict
from pathlib import Path

import workbench_paths as wp

DIRECTIONS = ["小球藻与微藻", "合成生物学", "微生物与生化药学", "生物制药", "生物学", "其他"]

DEFAULT_LIB = wp.DEST_ROOT
DEFAULT_STATE_DIR = wp.STATE_DIR


def esc(s):
    return html.escape(str(s))


def read_field(text, name):
    # [ \t] 而非 \s：\s 会越过换行，把空字段的「下一行」误读成字段值
    m = re.search(rf"^- {re.escape(name)}：[ \t]*(.+)$", text, re.M)
    return m.group(1).strip() if m else ""


def norm(t):
    return re.sub(r"[^a-z0-9]", "", t.lower())


def scan_cards(lib):
    """扫描全库卡片。返回 list[dict]，每项含路径、标题、主题方向、DOI、年份等。"""
    cards = []
    for p in sorted(Path(lib).rglob("*.md")):
        if p.name.startswith("待办") or p.name.startswith("文献库分类"):
            continue
        try:
            txt = p.read_text(encoding="utf-8")
        except OSError:
            continue
        try:
            rel, parent = str(p.relative_to(lib)), p.parent.relative_to(lib).as_posix()
        except ValueError:
            rel, parent = str(p), ""
        cards.append({
            "path": p,
            "rel": rel,
            "title": read_field(txt, "标题") or (p.stem[6:] if p.stem.startswith("20") else p.stem),
            "topic": read_field(txt, "主题方向"),
            "doi": read_field(txt, "DOI"),
            "year": read_field(txt, "年份"),
            "dir": p.parent.name,
            "parent": parent,
            "txt": txt,
        })
    return cards


def load_review(review_path):
    """读复核清单。缺失时返回空判定（清单仍可生成，①与5a为空）。"""
    try:
        review = json.loads(Path(review_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set(), set()
    return ({x["file"] for x in review if x.get("new") == "通过"},
            {x["file"] for x in review if x.get("new") == "明确跑题"})


def table(rows, cols):
    """渲染一张表；序号列由本函数生成，每张表都从 1 开始。"""
    if not rows:
        return '<p class="muted">（无）</p>'
    head = "<tr><th>#</th>" + "".join(f"<th>{esc(c[0])}</th>" for c in cols) + "</tr>"
    body = ""
    for n, r in enumerate(rows, 1):
        body += f"<tr><td>{n}</td>" + "".join(f"<td>{esc(c[1](r))}</td>" for c in cols) + "</tr>"
    return f"<table>{head}{body}</table>"


def build(lib=DEFAULT_LIB, review_path=None, state_dir=DEFAULT_STATE_DIR):
    """只读扫描并生成清单。返回 (html 文本, 统计 dict)。不写任何文件。"""
    lib = Path(lib)
    review_path = Path(review_path) if review_path else Path(state_dir) / "quarantine_review_2026-12-21.json"
    cards = scan_cards(lib)
    pass_files, offtopic_files = load_review(review_path)

    # 顶层隔离区（按日期分批）
    iso_top = lib / "_隔离待核"
    iso_by_date = defaultdict(list)
    for d in sorted(iso_top.iterdir()) if iso_top.exists() else []:
        if d.is_dir():
            for f in sorted(d.glob("*.md")):
                iso_by_date[d.name].append(f)
    iso_files = [f for v in iso_by_date.values() for f in v]

    # 标题归一化去重（隔离区两批次之间）
    iso_seen, iso_dups = {}, []
    for f in iso_files:
        k = norm(f.stem)
        if k in iso_seen:
            iso_dups.append((f, iso_seen[k]))
        else:
            iso_seen[k] = f

    iso_cards = [c for c in cards if "_隔离待核" in c["parent"]]

    def hits_of(fname):
        return [c for c in iso_cards if c["path"].name == fname
                or c["path"].name.startswith(fname[:-3])]

    # ① 移回：复核判「通过」的隔离文献；每个 file 取隔离区里的一份代表
    move_back = []
    for f in sorted(pass_files):
        hits = hits_of(f)
        if hits:
            move_back.append(dict(hits[0], dup_count=len(hits) - 1))

    # ③ 补齐方向字段
    no_topic = [c for c in cards if (not c["topic"] or c["topic"] in ("其他", "")) and c["dir"] != "其他"]

    # ④ 修正全文标记：正文目录但同名 PDF 不存在
    no_pdf = []
    for c in cards:
        if "_隔离待核" in c["parent"] or "_仅元数据无PDF" in c["parent"]:
            continue
        if not c["path"].with_suffix(".pdf").exists():
            no_pdf.append(c)

    # ⑤a 明确跑题
    offtopic = []
    for f in sorted(offtopic_files):
        hits = hits_of(f)
        if hits:
            offtopic.append(dict(hits[0], dup_count=len(hits) - 1))
    # ⑤b 年份异常（2027）：按文件名前缀判定并按文件名去重
    seen_2027, bad_year = set(), []
    for c in cards:
        if c["path"].name.startswith("2027_") and c["path"].name not in seen_2027:
            seen_2027.add(c["path"].name)
            bad_year.append(c)

    stats = {"cards": len(cards), "move_back": len(move_back), "merge_iso": len(iso_files),
             "iso_dup": len(iso_dups), "no_topic": len(no_topic), "no_pdf": len(no_pdf),
             "offtopic": len(offtopic), "bad_year": len(bad_year)}

    today = datetime.date.today().isoformat()
    parts = ["""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>待办操作逐条清单 __DATE__</title>
<style>
@page{size:A4;margin:14mm}
*{box-sizing:border-box}
body{margin:0;background:#f6f8fb;color:#1b2431;font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:13px;line-height:1.6}
.wrap{max-width:1080px;margin:0 auto;padding:28px 24px 60px}
h1{font-size:23px;margin:0 0 6px}h2{font-size:17px;margin:30px 0 8px;padding-left:10px;border-left:4px solid #2563eb}
h3{font-size:14px;margin:18px 0 6px}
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
<p class="sub">生成时间 __DATE__ · 依据《文献库分类方法 v1.0 与应用报告》· 只读扫描，<b>未移动/删除任何文件</b></p>
<div class="note"><b>执行原则：</b>清单已逐条列出具体文件。逐条核对授权后，先全量备份，再每批 ≤10 件、走回收站执行；删除类操作可恢复。</div>
""".replace("__DATE__", today)]

    parts.append(f'<h2>① 移回正库（复核判「通过」的隔离文献，共 {len(move_back)} 篇）</h2>')
    parts.append(table(move_back, [
        ("标题", lambda c: c["title"][:90]),
        ("当前位置", lambda c: c["rel"]),
        ("重复副本", lambda c: f"另有 {c['dup_count']} 份（见②去重）" if c.get("dup_count") else "—"),
        ("DOI", lambda c: c["doi"]),
    ]))

    parts.append(f'<h2>② 合并隔离区（取消按日期分批，统一入口；共 {len(iso_files)} 篇，重复 {len(iso_dups)} 篇）</h2>')
    parts.append('<p class="muted">顶层按日期目录：' + "、".join(f"{k} {len(v)}篇" for k, v in iso_by_date.items()) + '</p>')
    firsts = {a for _, a in iso_dups}
    parts.append(table(iso_files, [
        ("文件名", lambda c: c.name[:95]),
        ("来源批次", lambda c: c.parent.name),
        ("建议动作", lambda c: "去重合并（保留一份）" if c in firsts else "移入统一隔离入口"),
    ]))

    parts.append(f'<h2>③ 补齐方向字段（主题方向为空，共 {len(no_topic)} 篇）</h2>')
    parts.append(table(no_topic, [
        ("标题", lambda c: c["title"][:80]),
        ("当前位置", lambda c: c["rel"]),
        ("建议方向", lambda c: "按标题/摘要锚点判定（见方法 v1.0 §3）"),
    ]))

    parts.append(f'<h2>④ 修正全文标记（正文目录却无同名 PDF，共 {len(no_pdf)} 篇）</h2>')
    parts.append(table(no_pdf, [
        ("标题", lambda c: c["title"][:80]),
        ("当前位置", lambda c: c["rel"]),
        ("建议动作", lambda c: "移入对应方向的 _仅元数据无PDF/"),
    ]))

    parts.append(f'<h2>⑤ 清理（明确跑题 {len(offtopic)} 篇 + 年份异常 2027 {len(bad_year)} 篇）</h2>')
    parts.append('<h3>5a 明确跑题（维持隔离）</h3>')
    parts.append(table(offtopic, [
        ("标题", lambda c: c["title"][:90]),
        ("当前位置", lambda c: c["rel"]),
    ]))
    parts.append('<h3>5b 年份异常（2027，待核）</h3>')
    parts.append(table(bad_year, [
        ("标题", lambda c: c["title"][:90]),
        ("当前位置", lambda c: c["rel"]),
        ("DOI", lambda c: c["doi"]),
    ]))

    parts.append(f"""<div class="warn"><b>如实说明：</b>① PDF 版权受限，仅 OA 可合法下载全文，「无 PDF」不等于获取失败；② 「移回」沿用复核判定，本次未擅自归类；③ 多标签主方向优先级是建议规则，可调整后重跑；④ 本清单为只读扫描结果，数字与《分类方法与应用报告》可能有个位数差异（本次全库 {len(cards)} 张）。</div>
<footer>生成脚本：export_pending_ops.py · 数据来源：对目标库的只读扫描 · 所有落盘动作待逐条授权后执行。</footer>
</div></body></html>""")
    return "\n".join(parts), stats


def main(argv=None):
    ap = argparse.ArgumentParser(description="只读导出待办操作逐条清单（不改动任何文献文件）")
    ap.add_argument("--lib", default=str(DEFAULT_LIB), help="文献库根目录")
    ap.add_argument("--review", default="", help="复核清单 JSON（默认取 state_dir 下 12-21 那份）")
    ap.add_argument("--state-dir", default=str(DEFAULT_STATE_DIR))
    ap.add_argument("--out", default="", help="输出 HTML（默认写到文献库根目录）")
    a = ap.parse_args(argv)
    text, stats = build(a.lib, a.review or None, a.state_dir)
    out = Path(a.out) if a.out else Path(a.lib) / f"待办操作逐条清单_{datetime.date.today().isoformat()}.html"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(text, encoding="utf-8")
    print("输出:", out)
    print("①移回", stats["move_back"], "②合并", stats["merge_iso"], "(重复", stats["iso_dup"], ")",
          "③补字段", stats["no_topic"], "④修标记", stats["no_pdf"],
          "⑤跑题", stats["offtopic"], "年份异常", stats["bad_year"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
