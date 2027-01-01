# -*- coding: utf-8 -*-
"""刷新「全任务成果清单」：扫描文献目录 + 关联四轮采集状态文件，按新模式生成 HTML。

新模式：近三年（≥2024）· 年份优先（2026→2025→2024）· 各年份内最新优先。
运行：python refresh_inventory.py   （无参数，纯本地文件操作，不联网）
"""
import re, json, html, sys
from collections import defaultdict, Counter
from pathlib import Path

# 路径单一事实来源：workbench_paths 统一读 config.json 的 meta.bases
sys.path.insert(0, str(Path(__file__).resolve().parent))
import workbench_paths as wp
ROOT = wp.DEST_ROOT
STATE_DIR = wp.STATE_DIR
OUT = ROOT / '全任务成果清单.html'
LINK_CHECK_STATE = wp.STATE_LINK_CHECK

def load_link_check() -> dict:
    """P2-2：读每月链接抽检结果，返回 {url: status}（仅 dead 需标注）。"""
    try:
        if not LINK_CHECK_STATE.exists():
            return {}
        d = json.loads(LINK_CHECK_STATE.read_text(encoding='utf-8'))
        return {r['url']: r.get('status', 'unknown') for r in d.get('results', [])}
    except Exception:
        return {}

TASK_LABELS = {
    'harvest_state_2026-12-09.json': '补跑·12-09',
    'harvest_state_2026-12-13.json': '补跑·12-13',
    'harvest_state_2026-12-19.json': '补跑·12-19',
}

def esc(s):
    return html.escape(s or '')

def norm(s):
    return re.sub(r'[^a-z0-9]', '', (s or '').lower())

def load_task_map():
    mapping = {}
    for fn, label in TASK_LABELS.items():
        p = STATE_DIR / fn
        if not p.exists():
            continue
        d = json.loads(p.read_text(encoding='utf-8'))
        for paper in d.get('papers', []):
            doi = (paper.get('doi') or '').strip().lower()
            title = (paper.get('title') or '').strip()[:60].lower()
            if doi:
                mapping[doi] = label
            if title:
                mapping[title] = label
    # 当日/最近状态文件（默认 harvest_state.json）
    for fn in sorted(STATE_DIR.glob('harvest_state_*.json')):
        d = json.loads(fn.read_text(encoding='utf-8'))
        base = d.get('base_date', '')
        label = f'采集·{base}' if base else '采集'
        for paper in d.get('papers', []):
            doi = (paper.get('doi') or '').strip().lower()
            title = (paper.get('title') or '').strip()[:60].lower()
            if doi:
                mapping.setdefault(doi, label)
            if title:
                mapping.setdefault(title, label)
    return mapping

from urllib.parse import quote as _urlquote

def build_download_links(md: Path, doi: str, pmid: str, pmcid: str, orig_url: str,
                         has_pdf: bool, has_fulltext: bool = False,
                         pdf_path: Path | None = None,
                         text_path: Path | None = None) -> list[tuple[str, str]]:
    """返回 [(标签, URL)]：本地 PDF / 全文文本优先，其余给可获取全文的外部链接。"""
    links = []
    if has_pdf:
        # 清单 HTML 位于 ROOT 下，用相对路径可直接打开本地 PDF
        p = pdf_path or md.with_suffix('.pdf')
        rel = p.relative_to(ROOT).as_posix()
        links.append(("本地PDF", "./" + _urlquote(rel)))
    if has_fulltext:
        t = text_path or md.with_suffix('.fulltext.md')
        rel_t = t.relative_to(ROOT).as_posix()
        links.append(("全文文本", "./" + _urlquote(rel_t)))
    if pmcid:
        links.append(("PMC全文", "https://pmc.ncbi.nlm.nih.gov/articles/" + pmcid + "/"))
    if doi:
        links.append(("DOI", "https://doi.org/" + doi.strip().rstrip('.')))
    if orig_url and not any(u.startswith(("https://doi.org", "https://pmc.ncbi")) or u.startswith("./") for _, u in links):
        links.append(("原文", orig_url))
    elif orig_url and not has_pdf and not pmcid:
        links.append(("原文", orig_url))
    if not links and pmid:
        links.append(("PubMed", "https://pubmed.ncbi.nlm.nih.gov/" + pmid + "/"))
    return links

def _build_asset_index():
    """全库按卡片 stem 建立 PDF / 全文文本索引，兼容补下载后卡片仍在 _仅元数据无PDF 子目录。"""
    pdfs = {}
    for p in ROOT.rglob('*.pdf'):
        pdfs.setdefault(p.stem, p)
    texts = {}
    for p in ROOT.rglob('*.fulltext.md'):
        texts.setdefault(p.name[:-len('.fulltext.md')], p)
    return pdfs, texts


def scan_cards(task_map):
    items = []
    pdf_by_stem, text_by_stem = _build_asset_index()
    # P3-5：预先建归一化标题索引，替代每张卡片全量遍历 task_map 的 O(N×M)
    title_index = {}
    for k, v in task_map.items():
        if len(k) > 20:
            title_index[norm(k)] = v
    for md in ROOT.rglob('*.md'):
        if md.name in ('全任务成果清单.html', '采集归档验收报告.html'):
            continue
        # 隔离待核目录：质量关口判定跑题/待核的条目，不计入正式成果清单
        if any(part == wp.QUARANTINE_DIR for part in md.parts):
            continue
        text = md.read_text(encoding='utf-8', errors='replace')
        m = re.search(r'^#\s+(.+)$', text, re.M)
        title = m.group(1).strip() if m else md.stem
        m = re.search(r'- 发表日期[：:]\s*([\d-]+)', text)
        pubdate = m.group(1) if m else ''
        m = re.search(r'- 年份[：:]\s*(\d{4})', text)
        year = m.group(1) if m else ''
        ym = re.match(r'(20\d{2})_', md.name)
        if ym:
            year = year or ym.group(1)
        if not year and pubdate:
            year = pubdate[:4]
        year = year or 'ND'
        m = re.search(r'- 主题方向[：:]\s*(.+)', text)
        topic = m.group(1).strip() if m else ''
        if not topic:
            parts = md.relative_to(ROOT).parts
            topic = parts[1] if len(parts) > 1 else '其他'
        m = re.search(r'- 来源[：:]\s*(.+)', text)
        origin = m.group(1).strip() if m else ''
        m = re.search(r'- DOI[：:]\s*(.+)', text)
        doi = m.group(1).strip() if m else ''
        # 年份误标兜底：年份 > 今年+1 时，用 DOI 中的年份纠正（防 2027 之类脏数据）
        import datetime as _dt
        max_year = _dt.date.today().year + 1
        if year.isdigit() and int(year) > max_year:
            doi_year = ''
            dm = re.search(r'/(20\d{2})[./]', doi)
            if dm:
                doi_year = dm.group(1)
            if doi_year and 2000 <= int(doi_year) <= max_year:
                year = doi_year
        m = re.search(r'PMID[：:]\s*(\d+)', text)
        pmid = m.group(1) if m else ''
        m = re.search(r'PMCID[：:]\s*(PMC\d+)', text)
        pmcid = m.group(1) if m else ''
        m = re.search(r'- 原文链接[：:]\s*(https?://\S+)', text)
        orig_url = m.group(1).strip() if m else ''
        task = ''
        if 'Zotero' in origin:
            task = 'Zotero迁移'
        else:
            key = doi.strip().lower() or title[:60].lower()
            task = task_map.get(key, '')
            if not task:
                nt = norm(title)
                task = title_index.get(nt, '')
                if not task and len(nt) > 25:
                    for k, v in title_index.items():
                        if k and nt in k:
                            task = v; break
            if not task:
                task = '采集·批次未细分'
        pdf_path = md.with_suffix('.pdf') if md.with_suffix('.pdf').exists() else pdf_by_stem.get(md.stem)
        text_path = md.with_suffix('.fulltext.md') if md.with_suffix('.fulltext.md').exists() else text_by_stem.get(md.stem)
        has_pdf = pdf_path is not None
        has_fulltext = text_path is not None
        links = build_download_links(md, doi, pmid, pmcid, orig_url, has_pdf, has_fulltext,
                                     pdf_path=pdf_path, text_path=text_path)
        items.append({
            'title': title, 'year': year, 'pubdate': pubdate, 'topic': topic,
            'task': task, 'has_pdf': has_pdf, 'has_fulltext': has_fulltext,
            'doi': doi, 'pmid': pmid, 'pmcid': pmcid, 'orig_url': orig_url,
            'links': links,
            'card_rel': md.relative_to(ROOT).as_posix(),
        })
    # 去重：DOI 优先、标题兜底的两级键（口径稳定，改键不再让篇数漂移）
    seen = {}
    for it in items:
        doi_key = (it.get('doi') or '').strip().lower().rstrip('.')
        key = ('doi:' + doi_key) if doi_key.startswith('10.') else ('title:' + norm(it['title'])[:80])
        if key not in seen or (it['has_pdf'] and not seen[key]['has_pdf']):
            seen[key] = it
    items = list(seen.values())
    # 统计同题不同 DOI 的条目数，供清单标注可追溯
    by_title = defaultdict(set)
    for it in items:
        by_title[norm(it['title'])[:80]].add((it.get('doi') or '').strip().lower())
    same_title_multi_doi = sum(1 for s in by_title.values() if len(s) > 1)
    items.sort(key=lambda x: (x['year'], x['pubdate'] or x['year']), reverse=True)
    return items, {'same_title_multi_doi': same_title_multi_doi}

def patch_cards_with_links():
    """给元数据卡片补「下载链接」区块；补下载成功后刷新已有区块的本地 PDF/全文文本链接。"""
    patched = 0
    pdf_by_stem, text_by_stem = _build_asset_index()
    for md in ROOT.rglob('*.md'):
        if md.name in ('全任务成果清单.html', '采集归档验收报告.html'):
            continue
        if any(part == wp.QUARANTINE_DIR for part in md.parts):
            continue
        text = md.read_text(encoding='utf-8', errors='replace')
        pdf_path = md.with_suffix('.pdf') if md.with_suffix('.pdf').exists() else pdf_by_stem.get(md.stem)
        text_path = md.with_suffix('.fulltext.md') if md.with_suffix('.fulltext.md').exists() else text_by_stem.get(md.stem)
        has_pdf, has_fulltext = pdf_path is not None, text_path is not None
        if '## 下载链接' in text:
            # 已有链接区块：只有当新拿到本地 PDF / 全文文本且区块尚未包含时才更新
            m_blk = re.search(r'## 下载链接\n(.*?)(?=\n## |\Z)', text, re.S)
            old_blk = m_blk.group(1) if m_blk else ''
            need_pdf = has_pdf and '本地PDF' not in old_blk
            need_text = has_fulltext and '全文文本' not in old_blk
            if not (need_pdf or need_text):
                continue
            doi = pmid = pmcid = orig_url = ''
            m = re.search(r'- DOI[：:]\s*(.+)', text); doi = m.group(1).strip() if m else ''
            m = re.search(r'PMID[：:]\s*(\d+)', text); pmid = m.group(1) if m else ''
            m = re.search(r'PMCID[：:]\s*(PMC\d+)', text); pmcid = m.group(1) if m else ''
            m = re.search(r'- 原文链接[：:]\s*(https?://\S+)', text); orig_url = m.group(1).strip() if m else ''
            links = build_download_links(md, doi, pmid, pmcid, orig_url, has_pdf, has_fulltext,
                                         pdf_path=pdf_path, text_path=text_path)
            new_blk = '\n' + '\n'.join(f'- [{lab}]({url})' for lab, url in links) + '\n'
            text = text[:m_blk.start(1)] + new_blk + text[m_blk.end(1):]
            md.write_text(text, encoding='utf-8')
            patched += 1
            continue
        doi = pmid = pmcid = orig_url = ''
        m = re.search(r'- DOI[：:]\s*(.+)', text); doi = m.group(1).strip() if m else ''
        m = re.search(r'PMID[：:]\s*(\d+)', text); pmid = m.group(1) if m else ''
        m = re.search(r'PMCID[：:]\s*(PMC\d+)', text); pmcid = m.group(1) if m else ''
        m = re.search(r'- 原文链接[：:]\s*(https?://\S+)', text); orig_url = m.group(1).strip() if m else ''
        links = build_download_links(md, doi, pmid, pmcid, orig_url, has_pdf, has_fulltext,
                                     pdf_path=pdf_path, text_path=text_path)
        if not links:
            continue
        block = '\n## 下载链接\n\n' + '\n'.join(f'- [{lab}]({url})' for lab, url in links) + '\n'
        # 插在「## 摘要」之前，保持摘要在末尾
        if '\n## 摘要' in text:
            text = text.replace('\n## 摘要', block + '\n## 摘要', 1)
        else:
            text = text.rstrip() + '\n' + block
        md.write_text(text, encoding='utf-8')
        patched += 1
    return patched

def main():
    patched = patch_cards_with_links()
    print(f'卡片补下载链接：{patched} 张')
    items, scan_stat = scan_cards(load_task_map())
    link_status = load_link_check()  # P2-2：每月抽检的失效链接标注
    by_year = defaultdict(list)
    for it in items:
        by_year[it['year']].append(it)
    year_c = Counter(it['year'] for it in items)
    task_c = Counter(it['task'] for it in items)
    pdf_n = sum(1 for it in items if it['has_pdf'])

    def task_class(t):
        if 'Zotero' in t: return 'tz'
        if '未细分' in t: return 'tx'
        if '12-20' in t: return 't0'
        if '12-19' in t: return 't1'
        if '12-13' in t: return 't2'
        if '12-09' in t: return 't3'
        return 't4'

    def badge(it):
        if it['has_pdf']:
            return '<span class="badge pdf">PDF</span>'
        if it.get('has_fulltext'):
            return '<span class="badge fulltext">全文文本</span>'
        return '<span class="badge meta">元数据</span>'
    def links_html(it):
        out = []
        for label, url in it.get('links', []):
            cls = 'dl-local' if label in ('本地PDF', '全文文本') else 'dl-ext'
            tag = ''
            if link_status.get(url) == 'dead':
                tag = '<span class="dl-dead" title="每月抽检标记为失效，请手动核对">⚠</span>'
            out.append(f'{tag}<a class="dl {cls}" href="{esc(url)}" target="_blank" rel="noopener">{esc(label)}</a>')
        return ' '.join(out) or '<span class="dl-none">—</span>'
    sections = []
    for year in sorted(by_year, reverse=True):
        rows = []
        for it in by_year[year]:
            rows.append(
                f'<tr><td class="date">{esc(it["pubdate"] or it["year"])}</td>'
                f'<td class="title">{esc(it["title"])}</td>'
                f'<td>{esc(it["topic"].split(",")[0])}</td>'
                f'<td><span class="task {task_class(it["task"])}">{esc(it["task"])}</span></td>'
                f'<td>{badge(it)}</td>'
                f'<td class="dlcell">{links_html(it)}</td></tr>'
            )
        sections.append(
            f'<h2>{esc(year)} 年 <span class="cnt">{len(by_year[year])} 篇</span></h2>'
            '<table><thead><tr><th style="width:96px">发表日期</th><th>标题</th>'
            '<th style="width:120px">方向</th><th style="width:135px">来源任务</th>'
            '<th style="width:70px">全文</th><th style="width:190px">下载链接</th></tr></thead><tbody>'
            + ''.join(rows) + '</tbody></table>'
        )
    task_rows = ''.join(f'<tr><td>{esc(k)}</td><td>{v}</td></tr>' for k, v in sorted(task_c.items(), key=lambda x: -x[1]))
    year_rows = ''.join(f'<tr><td>{esc(k)}</td><td>{v}</td></tr>' for k, v in sorted(year_c.items(), reverse=True))

    doc = f'''<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>全任务成果清单 · 近三年（年份优先 · 最新优先）</title>
<style>
:root{{--ink:#1b2431;--muted:#6b7c93;--line:#e4e9f0;--bg:#f7f9fc;--card:#fff;--accent:#2563eb}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);font-family:"Microsoft YaHei","PingFang SC",system-ui,sans-serif;font-size:14px;line-height:1.6}}
.wrap{{max-width:1080px;margin:0 auto;padding:32px 26px 70px}}
h1{{font-size:25px;margin:0 0 6px}}
h2{{font-size:18px;margin:30px 0 10px;padding-left:11px;border-left:4px solid var(--accent)}}
.cnt{{font-size:13px;color:var(--muted);font-weight:400}}
.sub{{color:var(--muted);margin:0 0 20px}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin:16px 0}}
.kpi{{background:var(--card);border:1px solid var(--line);border-radius:11px;padding:14px 16px}}
.kpi .n{{font-size:27px;font-weight:700;color:var(--accent);line-height:1.2}}
.kpi .l{{font-size:12px;color:var(--muted);margin-top:3px}}
.two{{display:grid;grid-template-columns:1fr 1fr;gap:18px}}
table{{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:11px;overflow:hidden;margin:10px 0}}
th,td{{padding:8px 12px;text-align:left;border-bottom:1px solid var(--line);font-size:13px}}
th{{background:#f1f5fb;font-weight:600}}
tbody tr:last-child td{{border-bottom:none}}
.date{{color:var(--muted);white-space:nowrap;font-variant-numeric:tabular-nums}}
.title{{line-height:1.45}}
.badge{{display:inline-block;padding:1px 8px;border-radius:20px;font-size:11px;white-space:nowrap}}
.badge.pdf{{background:#e8f7f0;color:#0f766e}}
.badge.meta{{background:#f2f4f7;color:#7b8794}}
.badge.fulltext{{background:#fef3c7;color:#92400e}}
.task{{display:inline-block;padding:1px 8px;border-radius:6px;font-size:11px;white-space:nowrap}}
.task.tz{{background:#eef2ff;color:#4338ca}}
.task.t3{{background:#fff4e6;color:#b45309}}
.task.t2{{background:#fff8e6;color:#a16207}}
.task.t1{{background:#f0fdf4;color:#15803d}}
.task.t0{{background:#ecfeff;color:#0e7490}}
.task.t4{{background:#f5f3ff;color:#6d28d9}}
.task.tx{{background:#f3f4f6;color:#6b7280}}
.dlcell{{white-space:nowrap}}
.dl{{display:inline-block;margin:1px 3px 1px 0;padding:1px 7px;border-radius:6px;font-size:11px;text-decoration:none;border:1px solid transparent}}
.dl-local{{background:#e8f7f0;color:#0f766e;border-color:#bfe6d9}}
.dl-local:hover{{background:#d3f0e4}}
.dl-ext{{background:#eef4ff;color:#1d4ed8;border-color:#d4e2fb}}
.dl-ext:hover{{background:#dfeaff}}
.dl-none{{color:#b9c2cf}}
.dl-dead{{color:#dc2626;font-weight:700;margin-right:2px}}
.note{{border-radius:11px;padding:12px 16px;margin:14px 0;border:1px solid #c8ede4;background:#effaf7;color:#0f766e;font-size:13px}}
code{{background:#eef1f7;padding:2px 6px;border-radius:5px;font-size:.9em;color:#1f3a68}}
footer{{margin-top:44px;padding-top:16px;border-top:1px solid var(--line);color:var(--muted);font-size:12px}}
@media print{{body{{background:#fff;font-size:10pt}}.wrap{{max-width:none;padding:0}}table,h2,.kpi{{page-break-inside:avoid}}}}
</style>
</head>
<body>
<div class="wrap">
  <h1>全任务成果清单</h1>
  <p class="sub">覆盖之前完成的全部任务 · 按新模式整理：仅近三年（≥2024）· 年份优先（2026→2025→2024）· 各年份内最新优先 · 目标目录 <code>D:\\OneDrive\\Desktop\\Workbuddy每日文献</code></p>

  <div class="kpis">
    <div class="kpi"><div class="n">{len(items)}</div><div class="l">文献总数（去重后）</div></div>
    <div class="kpi"><div class="n">{pdf_n}</div><div class="l">带 PDF 全文</div></div>
    <div class="kpi"><div class="n">{len(items) - pdf_n}</div><div class="l">仅元数据（无 PDF）</div></div>
    <div class="kpi"><div class="n">6</div><div class="l">覆盖主题方向</div></div>
  </div>

  <div class="note"><b>模式说明：</b>本清单把之前完成的所有任务成果统一纳入同一套标准——① 近三年门槛（2024 年起）；② 目录与清单均按发表年份降序排列，最新年份在最前；③ 同一年份内按发表日期降序，最新的在最前。三年外老文献已移入回收站（可恢复），不在此清单内。去重口径为 DOI 优先、标题兜底，本次检出 {scan_stat['same_title_multi_doi']} 组「同标题不同 DOI」条目（已按 DOI 分别保留，可追溯）。</div>
  <div class="note" style="border-color:#d4e2fb;background:#eef4ff;color:#1d4ed8"><b>下载链接说明：</b><span class="dl dl-local">本地PDF</span> 直接打开文献库中已下载的全文（相对路径）；<span class="dl dl-ext">PMC全文</span> 指向开放获取的 PMC 文章页（可下载 PDF）；<span class="dl dl-ext">DOI</span> 指向 doi.org 解析页；<span class="dl dl-ext">原文</span> 为数据来源提供的链接。仅开放获取文献可下载全文，非 OA 只能通过 DOI/原文链接跳转出版商页面。链接前带 <span class="dl-dead">⚠</span> 者为每月抽检（最多 10 条）标记为失效的外链，仅作提示、不阻断访问，请手动核对。</div>

  <h2>成果来源分布</h2>
  <div class="two">
    <table><thead><tr><th>来源任务</th><th>篇数</th></tr></thead><tbody>{task_rows}</tbody></table>
    <table><thead><tr><th>发表年份</th><th>篇数</th></tr></thead><tbody>{year_rows}</tbody></table>
  </div>

  <h2>逐篇明细（年份优先 · 最新优先）</h2>
  {''.join(sections)}

  <footer>生成时间由定时任务每日刷新 · 数据来源：四轮采集状态文件 + Zotero 迁移清单 + 文献目录元数据卡片；「批次未细分」为当日采集时状态文件未保留逐篇明细者，已如实标注。</footer>
</div>
</body>
</html>'''

    OUT.write_text(doc, encoding='utf-8')
    print(f'清单已刷新：{len(items)} 篇（PDF {pdf_n}），{OUT}')

if __name__ == '__main__':
    main()
