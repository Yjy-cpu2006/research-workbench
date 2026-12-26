# -*- coding: utf-8 -*-
"""harvest_store.py —— harvest 结构化状态库（P1-1，标准库 sqlite3，零依赖）。

设计取舍：
  - SQLite 保存逐轮检索、过滤链、归档结果、OA 命中、下载明细，解决同日多轮
    JSON 覆盖与累计 400+ 篇后的 O(N) 扫描开销；启用 WAL + busy_timeout 支持
    多轮/多线程并发写。
  - 仍导出与旧版完全一致的 harvest_state.json 与 harvest_state_YYYY-MM-DD.json，
    refresh_inventory.py / workbench.py / 定时任务 prompt 均无需改动。
  - 所有写库操作失败只告警不抛异常（降级为 JSON 直接落盘），新数据层不成为
    采集链路的单点故障。

CLI：
  python harvest_store.py --init
  python harvest_store.py --stats
  python harvest_store.py --export [--run-id 2026-12-25T16:30] [--out path.json]
  python harvest_store.py --search-meta
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent / "tasks_state" / "harvest.sqlite3"

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id          TEXT PRIMARY KEY,
    base_date       TEXT NOT NULL,
    window_from     TEXT,
    window_to       TEXT,
    window_days     INTEGER,
    year_min        INTEGER,
    keywords_json   TEXT DEFAULT '[]',
    sources_json    TEXT DEFAULT '[]',
    started_at      TEXT,
    finished_at     TEXT,
    duration_s      REAL DEFAULT 0,
    dry_run         INTEGER DEFAULT 0,
    status          TEXT DEFAULT 'running',
    raw             INTEGER DEFAULT 0,
    after_window    INTEGER DEFAULT 0,
    after_year      INTEGER DEFAULT 0,
    after_dedup     INTEGER DEFAULT 0,
    dropped_zotero  INTEGER DEFAULT 0,
    after_relevance INTEGER DEFAULT 0,
    after_gate      INTEGER DEFAULT 0,
    quarantined     INTEGER DEFAULT 0,
    q_offtopic      INTEGER DEFAULT 0,
    q_borderline    INTEGER DEFAULT 0,
    after_cap       INTEGER DEFAULT 0,
    fresh           INTEGER DEFAULT 0,
    pdf_ok          INTEGER DEFAULT 0,
    pdf_fail        INTEGER DEFAULT 0,
    fulltext_text_ok INTEGER DEFAULT 0,
    source_stat_json TEXT DEFAULT '{}',
    filter_stats_json TEXT DEFAULT '{}',
    metrics_json    TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_runs_date ON runs(base_date);

CREATE TABLE IF NOT EXISTS papers (
    run_id           TEXT NOT NULL,
    ident            TEXT NOT NULL,
    title            TEXT NOT NULL,
    doi              TEXT DEFAULT '',
    pmid             TEXT DEFAULT '',
    pmcid            TEXT DEFAULT '',
    date             TEXT DEFAULT '',
    year             TEXT DEFAULT '',
    source           TEXT DEFAULT '',
    topics_json      TEXT DEFAULT '[]',
    is_oa            INTEGER DEFAULT 0,
    url              TEXT DEFAULT '',
    pdf_downloaded   INTEGER DEFAULT 0,
    pdf_status       TEXT DEFAULT '',
    pdf_path         TEXT DEFAULT '',
    fulltext_text_path TEXT DEFAULT '',
    card_path        TEXT DEFAULT '',
    archived_dir     TEXT DEFAULT '',
    PRIMARY KEY (run_id, ident)
);
CREATE INDEX IF NOT EXISTS idx_papers_doi ON papers(doi);
CREATE INDEX IF NOT EXISTS idx_papers_title ON papers(title);

CREATE TABLE IF NOT EXISTS downloads (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT,
    doi         TEXT DEFAULT '',
    host        TEXT DEFAULT '',
    status      TEXT DEFAULT '',
    reason      TEXT DEFAULT '',
    elapsed_ms  INTEGER DEFAULT 0,
    ts          TEXT
);
CREATE INDEX IF NOT EXISTS idx_downloads_run ON downloads(run_id);

CREATE TABLE IF NOT EXISTS oa_hits (
    doi         TEXT PRIMARY KEY,
    url         TEXT NOT NULL,
    hits        INTEGER DEFAULT 1,
    last_hit    TEXT
);

CREATE TABLE IF NOT EXISTS quarantine (
    run_id        TEXT NOT NULL,
    title         TEXT NOT NULL,
    doi           TEXT DEFAULT '',
    kind          TEXT DEFAULT '',
    reason        TEXT DEFAULT '',
    suggested_dir TEXT DEFAULT '',
    card_path     TEXT DEFAULT '',
    ts            TEXT,
    PRIMARY KEY (run_id, title)
);
CREATE INDEX IF NOT EXISTS idx_quarantine_kind ON quarantine(kind);

CREATE TABLE IF NOT EXISTS source_calls (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id  TEXT,
    source  TEXT,
    keyword TEXT,
    count   INTEGER DEFAULT 0,
    error   TEXT DEFAULT '',
    ts      TEXT
);
CREATE INDEX IF NOT EXISTS idx_source_calls_run ON source_calls(run_id);
"""


def _j(obj, default=""):
    try:
        return json.dumps(obj, ensure_ascii=False)
    except Exception:
        return json.dumps(default, ensure_ascii=False)


def _lj(text, default):
    try:
        return json.loads(text) if text else default
    except Exception:
        return default


def safe(fn):
    """把一次数据库操作包成「失败只告警」的调用；新数据层不成为单点故障。"""
    def wrapper(self, *args, **kwargs):
        if not self.enabled:
            return None
        try:
            return fn(self, *args, **kwargs)
        except (sqlite3.Error, OSError) as e:
            print(f"  ⚠ [harvest_store] 数据库跳过（不影响 JSON）: {type(e).__name__}: {str(e)[:80]}",
                  file=sys.stderr, flush=True)
            self.enabled = False
            return None
    return wrapper


class HarvestStore:
    """SQLite 状态库封装；所有方法吞掉 sqlite3 异常，保证不阻断采集。"""

    def __init__(self, db_path: Path | str = DEFAULT_DB):
        self.db_path = Path(db_path)
        self.enabled = True

    def _connect(self):
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        # WAL 允许读（清单/工作台）与写（同日多轮）并发；仅本地盘使用
        try:
            conn.execute("PRAGMA journal_mode=WAL")
        except sqlite3.Error:
            pass
        return conn

    @safe
    def init_db(self):
        with closing(self._connect()) as conn:
            conn.executescript(SCHEMA)
            conn.commit()

    @safe
    def start_run(self, run_id: str, *, base_date: str, window_from: str, window_to: str,
                  window_days: int, year_min: int, keywords: list[str], sources: list[str],
                  started_at: str, dry_run: bool = False):
        with closing(self._connect()) as conn:
            conn.execute("""
                INSERT OR REPLACE INTO runs
                (run_id, base_date, window_from, window_to, window_days, year_min,
                 keywords_json, sources_json, started_at, dry_run, status)
                VALUES (?,?,?,?,?,?,?,?,?,?,'running')
            """, (run_id, base_date, window_from, window_to, window_days, year_min,
                  _j(keywords, []), _j(sources, []), started_at, int(dry_run)))
            conn.commit()

    @safe
    def update_filters(self, run_id: str, **counts):
        """写入过滤链各关计数（与 P1-2 search_meta.json 同源）。"""
        cols = [k for k in counts if k in {
            "raw", "after_window", "after_year", "after_dedup", "dropped_zotero",
            "after_relevance", "after_gate", "quarantined", "q_offtopic",
            "q_borderline", "after_cap", "fresh", "filter_stats_json", "source_stat_json",
        }]
        if not cols:
            return
        vals = [_j(counts[c], {}) if c.endswith("_json") else counts[c] for c in cols]
        sets = ", ".join(f"{c}=?" for c in cols)
        with closing(self._connect()) as conn:
            conn.execute(f"UPDATE runs SET {sets} WHERE run_id=?", vals + [run_id])
            conn.commit()

    @safe
    def add_source_calls(self, run_id: str, rows: list[dict]):
        if not rows:
            return
        now = dt.datetime.now().isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            conn.executemany(
                "INSERT INTO source_calls (run_id, source, keyword, count, error, ts) VALUES (?,?,?,?,?,?)",
                [(run_id, r.get("source", ""), r.get("keyword", ""), r.get("count", 0),
                  r.get("error", ""), now) for r in rows])
            conn.commit()

    @safe
    def add_quarantine(self, run_id: str, items: list[dict]):
        if not items:
            return
        now = dt.datetime.now().isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            conn.executemany("""
                INSERT OR REPLACE INTO quarantine
                (run_id, title, doi, kind, reason, suggested_dir, card_path, ts)
                VALUES (?,?,?,?,?,?,?,?)
            """, [(run_id, it.get("title", ""), it.get("doi", ""), it.get("kind", ""),
                   it.get("reason", ""), it.get("suggested_dir", ""),
                   it.get("card", ""), now) for it in items])
            conn.commit()

    @safe
    def add_downloads(self, run_id: str, rows: list[dict]):
        if not rows:
            return
        now = dt.datetime.now().isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            conn.executemany("""
                INSERT INTO downloads (run_id, doi, host, status, reason, elapsed_ms, ts)
                VALUES (?,?,?,?,?,?,?)
            """, [(run_id, r.get("doi", ""), r.get("host", ""), r.get("status", ""),
                   r.get("reason", ""), int(r.get("elapsed_ms", 0)), now) for r in rows])
            conn.commit()

    @safe
    def sync_oa_hits(self, oa_hits: dict):
        """把内存中的 DOI→URL 命中同步进库（累计命中次数）。"""
        if not oa_hits:
            return
        now = dt.datetime.now().isoformat(timespec="seconds")
        with closing(self._connect()) as conn:
            for doi, url in oa_hits.items():
                if not (doi and url):
                    continue
                conn.execute("""
                    INSERT INTO oa_hits (doi, url, hits, last_hit) VALUES (?,?,1,?)
                    ON CONFLICT(doi) DO UPDATE SET
                        url=excluded.url, hits=oa_hits.hits+1, last_hit=excluded.last_hit
                """, (doi, url, now))
            conn.commit()

    @safe
    def load_oa_hits(self) -> dict:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT doi, url FROM oa_hits").fetchall()
            return {r["doi"]: r["url"] for r in rows if r["doi"] and r["url"]}

    @safe
    def finish_run(self, run_id: str, *, result: dict, metrics: dict,
                   finished_at: str, status: str = "ok"):
        """落盘整轮结果：runs 汇总 + papers 明细 + 下载明细。"""
        filter_stats = result.get("filter_stats", {})
        with closing(self._connect()) as conn:
            conn.execute("""
                UPDATE runs SET
                  finished_at=?, duration_s=?, status=?, raw=?, after_window=?,
                  after_year=?, after_dedup=?, dropped_zotero=?, after_relevance=?,
                  after_gate=?, quarantined=?, q_offtopic=?, q_borderline=?, after_cap=?,
                  fresh=?, pdf_ok=?, pdf_fail=?, fulltext_text_ok=?,
                  source_stat_json=?, filter_stats_json=?, metrics_json=?
                WHERE run_id=?
            """, (finished_at, float(metrics.get("total_duration_s", 0)), status,
                  int(result.get("raw", 0)), int(result.get("after_window", 0)),
                  int(filter_stats.get("after_year", 0)), int(result.get("after_dedup", 0)),
                  int(result.get("dropped_zotero", 0)), int(filter_stats.get("after_relevance", 0)),
                  int(filter_stats.get("after_gate", 0)), int(result.get("quarantined", 0)),
                  int(filter_stats.get("q_offtopic", 0)), int(filter_stats.get("q_borderline", 0)),
                  int(filter_stats.get("after_cap", 0)), int(result.get("fresh", 0)),
                  int(result.get("pdf_ok", 0)), int(result.get("pdf_fail", 0)),
                  int(result.get("fulltext_text_ok", 0)),
                  _j(result.get("source_stat", {}), {}), _j(filter_stats, {}), _j(metrics, {}),
                  run_id))
            conn.executemany("""
                INSERT OR REPLACE INTO papers
                (run_id, ident, title, doi, pmid, pmcid, date, year, source, topics_json,
                 is_oa, url, pdf_downloaded, pdf_status, pdf_path, fulltext_text_path,
                 card_path, archived_dir)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, [(
                run_id,
                (p.get("doi") and "doi:" + p["doi"].lower())
                or (p.get("pmid") and "pmid:" + str(p["pmid"]))
                or "title:" + p.get("title", "")[:80],
                p.get("title", ""), p.get("doi", ""), p.get("pmid", ""), p.get("pmcid", ""),
                p.get("date", ""), p.get("year", ""), p.get("source", ""),
                _j(p.get("topics", []), []), int(bool(p.get("is_oa"))), p.get("url", ""),
                int(bool(p.get("pdf_downloaded"))), p.get("pdf_status", ""), p.get("pdf", ""),
                p.get("fulltext_text", ""), p.get("card", ""),
                p.get("archived_dir", ""),
            ) for p in result.get("papers", [])])
            conn.commit()

    @safe
    def export_state(self, run_id: str | None = None) -> dict | None:
        """从 SQLite 还原旧版 harvest_state.json 结构（兼容下游消费）。"""
        with closing(self._connect()) as conn:
            if run_id:
                row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM runs WHERE status='ok' ORDER BY finished_at DESC LIMIT 1").fetchone()
            if not row:
                return None
            r = dict(row)
            papers = conn.execute(
                "SELECT * FROM papers WHERE run_id=? ORDER BY date DESC, title", (r["run_id"],)
            ).fetchall()
            return {
                "run_id": r["run_id"],
                "base_date": r["base_date"],
                "window": [r["window_from"], r["window_to"]],
                "window_days": r["window_days"],
                "keywords": _lj(r["keywords_json"], []),
                "sources": _lj(r["sources_json"], []),
                "source_stat": _lj(r["source_stat_json"], {}),
                "raw": r["raw"],
                "after_window": r["after_window"],
                "after_dedup": r["after_dedup"],
                "dropped_zotero": r["dropped_zotero"],
                "fresh": r["fresh"],
                "quarantined": r["quarantined"],
                "filter_stats": _lj(r["filter_stats_json"], {}),
                "papers": [{
                    "title": p["title"], "doi": p["doi"], "date": p["date"],
                    "source": p["source"], "topics": _lj(p["topics_json"], []),
                    "is_oa": bool(p["is_oa"]),
                    "pdf_downloaded": bool(p["pdf_downloaded"]),
                    "pdf_status": p["pdf_status"],
                    "fulltext_text": p["fulltext_text_path"],
                    "card": p["card_path"],
                    "pdf": p["pdf_path"],
                    "archived_dir": p["archived_dir"],
                } for p in papers],
                "pdf_ok": r["pdf_ok"], "pdf_fail": r["pdf_fail"],
                "fulltext_text_ok": r["fulltext_text_ok"],
                "metrics": _lj(r["metrics_json"], {}),
            }

    @safe
    def stats(self) -> dict:
        with closing(self._connect()) as conn:
            one = lambda sql: conn.execute(sql).fetchone()[0]
            return {
                "runs": one("SELECT COUNT(*) FROM runs"),
                "ok_runs": one("SELECT COUNT(*) FROM runs WHERE status='ok'"),
                "papers": one("SELECT COUNT(*) FROM papers"),
                "pdf_ok": one("SELECT COUNT(*) FROM papers WHERE pdf_downloaded=1"),
                "fulltext_text": one("SELECT COUNT(*) FROM papers WHERE fulltext_text_path<>''"),
                "downloads": one("SELECT COUNT(*) FROM downloads"),
                "oa_hits": one("SELECT COUNT(*) FROM oa_hits"),
                "quarantine": one("SELECT COUNT(*) FROM quarantine"),
                "db_bytes": self.db_path.stat().st_size if self.db_path.exists() else 0,
            }

    @safe
    def latest_filter_stats(self) -> dict | None:
        with closing(self._connect()) as conn:
            row = conn.execute("""
                SELECT run_id, base_date, keywords_json, sources_json, window_from, window_to,
                       window_days, year_min, source_stat_json, filter_stats_json, status
                FROM runs WHERE status='ok' ORDER BY finished_at DESC LIMIT 1
            """).fetchone()
            return dict(row) if row else None


def append_search_meta(state_dir: Path, entry: dict, max_runs: int = 30) -> Path:
    """P1-2：逐次检索快照落盘（runs 列表结构，与 quarantine_manifest 同形状）。

    记录每轮查询词、时间窗、各源逐词命中、过滤链各关剔除数，使「为什么今天
    只入库 N 篇」可追溯。仅保留最近 max_runs 轮，防止无限增长。
    """
    path = Path(state_dir) / "search_meta.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
        runs = raw.get("runs", []) if isinstance(raw, dict) else raw
        runs = [r for r in runs if isinstance(r, dict) and r.get("run_id") != entry.get("run_id")]
    except Exception:
        runs = []
    runs.append(entry)
    runs = runs[-max_runs:]
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(json.dumps({"runs": runs}, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def load_search_meta(state_dir: Path | str, last: int = 1) -> list[dict]:
    """兼容 {"runs":[...]} 与旧版纯列表；过滤非 dict 元素。"""
    path = Path(state_dir) / "search_meta.json"
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except Exception:
        return []
    runs = raw.get("runs", []) if isinstance(raw, dict) else raw
    return [r for r in runs if isinstance(r, dict)][-last:] if isinstance(runs, list) else []


def main():
    ap = argparse.ArgumentParser(description="harvest SQLite 状态库工具")
    ap.add_argument("--db", default=str(DEFAULT_DB))
    ap.add_argument("--init", action="store_true")
    ap.add_argument("--stats", action="store_true")
    ap.add_argument("--export", action="store_true")
    ap.add_argument("--search-meta", action="store_true")
    ap.add_argument("--last", type=int, default=1, help="--search-meta 显示最近 N 轮")
    ap.add_argument("--run-id", help="指定轮次（默认最新成功轮）")
    ap.add_argument("--out", help="导出目标路径（默认 stdout）")
    args = ap.parse_args()
    st = HarvestStore(args.db)
    if args.init:
        st.init_db()
        print("initialized", st.db_path)
    if args.stats:
        print(json.dumps(st.stats(), ensure_ascii=False, indent=2))
    if args.search_meta:
        metas = load_search_meta(Path(args.db).parent, args.last)
        print(json.dumps(metas if metas else st.latest_filter_stats(),
                         ensure_ascii=False, indent=2))
    if args.export:
        data = st.export_state(args.run_id)
        if data is None:
            print("no run found", file=sys.stderr)
            return 1
        payload = json.dumps(data, ensure_ascii=False, indent=2)
        if args.out:
            Path(args.out).write_text(payload, encoding="utf-8")
            print("exported", args.out)
        else:
            print(payload)
    if not any([args.init, args.stats, args.export, args.search_meta]):
        ap.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
