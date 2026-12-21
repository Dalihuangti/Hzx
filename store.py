#!/usr/bin/env python3
"""SQLite storage for CNINFO announcements, market snapshots and report runs."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import zlib
from pathlib import Path
from typing import Any

from fetch_cninfo import DATA_DIR, TZ

ROOT = Path(__file__).resolve().parent
DB_PATH = DATA_DIR / "cninfo_brief.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS announcements (
    announcement_id TEXT PRIMARY KEY,
    code TEXT NOT NULL,
    name TEXT,
    title TEXT NOT NULL,
    publish_date TEXT,
    pdf_url TEXT,
    size_kb INTEGER,
    first_seen TEXT NOT NULL,
    processed INTEGER NOT NULL DEFAULT 0,
    analyzed_date TEXT
);
CREATE INDEX IF NOT EXISTS idx_ann_code_date ON announcements(code, publish_date);
CREATE INDEX IF NOT EXISTS idx_ann_first_seen ON announcements(first_seen);

CREATE TABLE IF NOT EXISTS announcement_texts (
    announcement_id TEXT PRIMARY KEY,
    text_z BLOB,
    extracted_at TEXT
);

CREATE TABLE IF NOT EXISTS report_runs (
    report_date TEXT PRIMARY KEY,
    report_type TEXT NOT NULL,
    report_file TEXT NOT NULL,
    new_count INTEGER NOT NULL DEFAULT 0,
    created_at TEXT,
    delivered_at TEXT
);

CREATE TABLE IF NOT EXISTS market_snapshots (
    snapshot_date TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT,
    price REAL,
    change_pct REAL,
    total_market_cap REAL,
    pe_dynamic REAL,
    pb REAL,
    ps_ttm REAL,
    return_3m_pct REAL,
    benchmark_name TEXT,
    benchmark_return_3m_pct REAL,
    relative_return_pp REAL,
    source TEXT,
    fetched_at TEXT,
    PRIMARY KEY(snapshot_date, code)
);

CREATE TABLE IF NOT EXISTS daily_stats (
    stat_date TEXT NOT NULL,
    code TEXT NOT NULL,
    fetched_count INTEGER NOT NULL DEFAULT 0,
    new_count INTEGER NOT NULL DEFAULT 0,
    total_known INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(stat_date, code)
);
"""


def connect(db_path: Path | str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def upsert_announcements(
    conn: sqlite3.Connection, items: list[dict], first_seen: str
) -> list[str]:
    """Insert unseen announcements as unprocessed; return IDs newly inserted."""
    existing = {row[0] for row in conn.execute("SELECT announcement_id FROM announcements")}
    new_ids: list[str] = []
    for item in items:
        aid = str(item.get("announcementId") or item.get("announcement_id") or "")
        if not aid:
            continue
        if aid not in existing:
            new_ids.append(aid)
            existing.add(aid)
        conn.execute(
            """
            INSERT INTO announcements
              (announcement_id, code, name, title, publish_date, pdf_url, size_kb, first_seen, processed)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0)
            ON CONFLICT(announcement_id) DO UPDATE SET
              code=excluded.code,
              name=excluded.name,
              title=excluded.title,
              publish_date=excluded.publish_date,
              pdf_url=excluded.pdf_url,
              size_kb=excluded.size_kb
            """,
            (
                aid,
                item.get("code") or "",
                item.get("name") or "",
                item.get("title") or "",
                item.get("date") or "",
                item.get("pdfUrl") or "",
                int(item.get("size") or 0),
                first_seen,
            ),
        )
    conn.commit()
    return new_ids


def _row_to_item(row: sqlite3.Row) -> dict:
    return {
        "announcementId": row["announcement_id"],
        "code": row["code"],
        "name": row["name"],
        "title": row["title"],
        "date": row["publish_date"],
        "pdfUrl": row["pdf_url"],
        "size": row["size_kb"],
    }


def get_unprocessed(conn: sqlite3.Connection, code: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM announcements WHERE code=? AND processed=0 ORDER BY publish_date DESC",
        (code,),
    ).fetchall()
    return [_row_to_item(r) for r in rows]


def get_all_for_code(conn: sqlite3.Connection, code: str) -> list[dict]:
    rows = conn.execute(
        "SELECT * FROM announcements WHERE code=? ORDER BY publish_date DESC", (code,)
    ).fetchall()
    return [_row_to_item(r) for r in rows]


def get_announcement(conn: sqlite3.Connection, aid: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM announcements WHERE announcement_id=?", (aid,)
    ).fetchone()
    return _row_to_item(row) if row else None


def mark_processed(conn: sqlite3.Connection, ids: list[str], analyzed_date: str) -> None:
    if not ids:
        return
    conn.executemany(
        "UPDATE announcements SET processed=1, analyzed_date=? WHERE announcement_id=?",
        [(analyzed_date, aid) for aid in ids],
    )
    conn.commit()


def save_text(conn: sqlite3.Connection, aid: str, text: str) -> None:
    if not text:
        return
    now = dt.datetime.now(TZ).isoformat()
    conn.execute(
        """
        INSERT INTO announcement_texts(announcement_id, text_z, extracted_at)
        VALUES (?, ?, ?)
        ON CONFLICT(announcement_id) DO UPDATE SET text_z=excluded.text_z, extracted_at=excluded.extracted_at
        """,
        (aid, zlib.compress(text.encode("utf-8"), level=6), now),
    )
    conn.commit()


def record_daily_stats(
    conn: sqlite3.Connection, stat_date: str, code: str, fetched_count: int
) -> None:
    new_count = conn.execute(
        "SELECT COUNT(*) FROM announcements WHERE code=? AND first_seen=?",
        (code, stat_date),
    ).fetchone()[0]
    total_known = conn.execute(
        "SELECT COUNT(*) FROM announcements WHERE code=?", (code,)
    ).fetchone()[0]
    conn.execute(
        """
        INSERT INTO daily_stats(stat_date, code, fetched_count, new_count, total_known)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(stat_date, code) DO UPDATE SET
          fetched_count=excluded.fetched_count,
          new_count=excluded.new_count,
          total_known=excluded.total_known
        """,
        (stat_date, code, int(fetched_count), int(new_count), int(total_known)),
    )
    conn.commit()


def save_market_snapshot(conn: sqlite3.Connection, snapshot: dict | None) -> None:
    if not snapshot:
        return
    snapshot_date = (snapshot.get("period") or {}).get("end") or dt.datetime.now(TZ).strftime("%Y-%m-%d")
    now = dt.datetime.now(TZ).isoformat()
    for code, entry in (snapshot.get("companies") or {}).items():
        quote = entry.get("quote") or {}
        period = entry.get("period_return") or {}
        bench = entry.get("benchmark") or {}
        conn.execute(
            """
            INSERT INTO market_snapshots
              (snapshot_date, code, name, price, change_pct, total_market_cap, pe_dynamic, pb, ps_ttm,
               return_3m_pct, benchmark_name, benchmark_return_3m_pct, relative_return_pp, source, fetched_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(snapshot_date, code) DO UPDATE SET
              name=excluded.name, price=excluded.price, change_pct=excluded.change_pct,
              total_market_cap=excluded.total_market_cap, pe_dynamic=excluded.pe_dynamic,
              pb=excluded.pb, ps_ttm=excluded.ps_ttm, return_3m_pct=excluded.return_3m_pct,
              benchmark_name=excluded.benchmark_name, benchmark_return_3m_pct=excluded.benchmark_return_3m_pct,
              relative_return_pp=excluded.relative_return_pp, source=excluded.source, fetched_at=excluded.fetched_at
            """,
            (
                snapshot_date,
                code,
                entry.get("name") or quote.get("name"),
                quote.get("price"),
                quote.get("change_pct"),
                quote.get("total_market_cap"),
                quote.get("pe_dynamic"),
                quote.get("pb"),
                None,
                period.get("return_pct"),
                bench.get("name"),
                bench.get("return_pct"),
                entry.get("relative_return_pp"),
                snapshot.get("source"),
                now,
            ),
        )
    conn.commit()


def record_report(
    conn: sqlite3.Connection,
    report_date: str,
    report_type: str,
    report_file: str,
    new_count: int,
) -> None:
    now = dt.datetime.now(TZ).isoformat()
    conn.execute(
        """
        INSERT INTO report_runs(report_date, report_type, report_file, new_count, created_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(report_date) DO UPDATE SET
          report_type=excluded.report_type,
          report_file=excluded.report_file,
          new_count=excluded.new_count,
          created_at=excluded.created_at
        """,
        (report_date, report_type, report_file, int(new_count), now),
    )
    conn.commit()


def mark_report_delivered(conn: sqlite3.Connection, report_date: str) -> None:
    now = dt.datetime.now(TZ).isoformat()
    conn.execute(
        "UPDATE report_runs SET delivered_at=? WHERE report_date=?",
        (now, report_date),
    )
    conn.commit()


def get_report_row(conn: sqlite3.Connection, report_date: str) -> dict | None:
    row = conn.execute(
        "SELECT * FROM report_runs WHERE report_date=?", (report_date,)
    ).fetchone()
    return dict(row) if row else None


def latest_full_report(conn: sqlite3.Connection) -> str | None:
    row = conn.execute(
        "SELECT report_file FROM report_runs WHERE report_type='full' ORDER BY report_date DESC LIMIT 1"
    ).fetchone()
    return row[0] if row else None


def latest_report_context(conn: sqlite3.Connection, max_chars: int = 6000) -> str:
    row = conn.execute(
        "SELECT report_file FROM report_runs WHERE report_type='full' ORDER BY report_date DESC LIMIT 1"
    ).fetchone()
    if not row:
        row = conn.execute(
            "SELECT report_file FROM report_runs ORDER BY report_date DESC LIMIT 1"
        ).fetchone()
    if not row:
        return ""
    path = ROOT / row[0]
    if not path.exists():
        return ""
    text = path.read_text(encoding="utf-8")
    return text[:max_chars]


def get_db_summary(conn: sqlite3.Connection, codes: list[str]) -> dict[str, Any]:
    summary: dict[str, Any] = {"total": 0, "unprocessed": 0, "by_code": {}, "recent_days": []}
    for code in codes:
        total = conn.execute(
            "SELECT COUNT(*) FROM announcements WHERE code=?", (code,)
        ).fetchone()[0]
        pending = conn.execute(
            "SELECT COUNT(*) FROM announcements WHERE code=? AND processed=0", (code,)
        ).fetchone()[0]
        summary["by_code"][code] = {"total": total, "unprocessed": pending}
        summary["total"] += total
        summary["unprocessed"] += pending
    rows = conn.execute(
        "SELECT stat_date, code, fetched_count, new_count, total_known FROM daily_stats ORDER BY stat_date DESC LIMIT 12"
    ).fetchall()
    summary["recent_days"] = [dict(r) for r in rows]
    return summary


def seed_from_legacy(
    conn: sqlite3.Connection,
    baseline_date: str = "2026-12-17",
    baseline_file: str = "reports/2026-12-17.md",
) -> int:
    """Seed announcements from legacy JSON caches as already covered by the baseline report."""
    inserted = 0
    for path in sorted(DATA_DIR.glob("announcements_*.json")):
        data = json.loads(path.read_text(encoding="utf-8"))
        items = data.get("items", [])
        for item in items:
            aid = str(item.get("announcementId") or "")
            if not aid:
                continue
            exists = conn.execute(
                "SELECT 1 FROM announcements WHERE announcement_id=?", (aid,)
            ).fetchone()
            if exists:
                continue
            conn.execute(
                """
                INSERT INTO announcements
                  (announcement_id, code, name, title, publish_date, pdf_url, size_kb, first_seen, processed, analyzed_date)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    aid,
                    item.get("code") or "",
                    item.get("name") or "",
                    item.get("title") or "",
                    item.get("date") or "",
                    item.get("pdfUrl") or "",
                    int(item.get("size") or 0),
                    "2026-12-16",
                    baseline_date,
                ),
            )
            inserted += 1
        code = data.get("company", {}).get("code")
        if code:
            conn.commit()
            record_daily_stats(conn, "2026-12-16", code, len(items))
    conn.commit()
    if baseline_file:
        record_report(conn, baseline_date, "full", baseline_file, inserted)
    for d in ["2026-12-18", "2026-12-19", "2026-12-20", "2026-12-21"]:
        f = ROOT / "reports" / f"{d}.md"
        if f.exists() and not get_report_row(conn, d):
            record_report(conn, d, "no_update", f"reports/{d}.md", 0)
    return inserted
