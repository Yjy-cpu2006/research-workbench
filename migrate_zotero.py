# -*- coding: utf-8 -*-
"""把 Zotero 已归档的 PDF 复制到 OneDrive 文献目录，按 主题方向/年份/ 分类。

- 只读 zotero_pdf_inventory.json（由 export_zotero_pdfs.py 生成）
- 纯复制（shutil.copy2），不动 Zotero 原件
- 目标已存在同名文件则跳过（幂等，可重跑）
- 每篇 PDF 旁附一个 .md 元数据卡片（DOI/摘要/原 Zotero 分类/来源）
"""
from __future__ import annotations
import html, json, re, shutil, sys
from pathlib import Path

import workbench_paths as wp

# 路径统一取自 workbench_paths（config.json meta.bases），不再硬编码
INVENTORY = wp.STATE_ZOTERO_INV
DEST_ROOT = wp.DEST_ROOT
LOG = wp.LOG_DIR / "migrate_zotero.log"

_BLOCK = re.compile(r"</?(?:p|br|div|li|ul|ol|tr|td|th|h[1-6]|section|article|table)\b[^>]*>", re.I)

def clean(s: str) -> str:
    s = html.unescape(s or "")
    # 块级标签换成空格再剥其余标签：否则 "Abstract<br>text" 会粘成 "Abstracttext"
    s = _BLOCK.sub(" ", s)
    s = re.sub(r"<[^>]+>", "", s)
    s = re.sub(r'\s+', " ", s).strip()
    return s

def safe(s: str, maxlen: int = 100) -> str:
    s = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", s or "untitled")
    return s.strip().strip(".")[:maxlen]

def log(msg: str):
    line = msg
    if sys.stdout:
        print(line, flush=True)
    LOG.parent.mkdir(parents=True, exist_ok=True)
    with LOG.open("a", encoding="utf-8") as f:
        f.write(line + "\n")

def main():
    items = json.loads(INVENTORY.read_text(encoding="utf-8"))
    copied = skipped = 0
    log(f"=== Zotero PDF 迁移开始，共 {len(items)} 篇，目标 {DEST_ROOT} ===")
    for it in items:
        title = clean(it.get("title", ""))
        year = clean(it.get("year", "")) or "ND"
        topic = (it.get("topics") or ["其他"])[0]
        authors = ", ".join(clean(a) for a in it.get("authors", [])[:3])
        doi = clean(it.get("doi", ""))
        abstract = clean(it.get("abstract", ""))
        collections = " / ".join(clean(c) for c in it.get("collections", []))
        src = Path(it["file"])
        if not src.exists():
            log(f"  ✗ 源文件不存在: {src}")
            continue

        folder = DEST_ROOT / topic / year
        folder.mkdir(parents=True, exist_ok=True)
        base = f"{year}_{safe(title, 90)}"
        dst = folder / (base + ".pdf")
        card = folder / (base + ".md")

        if dst.exists() and dst.stat().st_size == src.stat().st_size:
            skipped += 1
            continue
        shutil.copy2(src, dst)
        copied += 1

        card.write_text(
            f"# {title}\n\n"
            f"- 作者：{authors}\n"
            f"- 年份：{year}\n"
            f"- DOI：{doi}\n"
            f"- 主题方向：{topic}\n"
            f"- 原 Zotero 分类：{collections}\n"
            f"- 来源：Zotero 已归档迁移\n"
            f"- 原文件：{src.name}\n\n"
            f"## 摘要\n\n{abstract}\n",
            encoding="utf-8",
        )
    log(f"=== 完成：复制 {copied} 篇，跳过（已存在）{skipped} 篇 ===")

if __name__ == "__main__":
    main()
