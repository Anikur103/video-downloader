"""Visitor analytics for Video Downloader.

SQLite-backed, no third-party service required. Tables:
  pageviews(id, ts, page, referrer, user_agent, ip_hash, day)
  downloads(id, ts, platform, quality, kind, status, day)

A "visitor" is approximated by (ip_hash, day) — one row per IP per day.
The DB file lives next to app.py (analytics.db) and is excluded from git.
"""
import hashlib
import os
import sqlite3
from datetime import date, datetime, timedelta, timezone

DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "analytics.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS pageviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    page TEXT NOT NULL,
    referrer TEXT NOT NULL DEFAULT '',
    user_agent TEXT NOT NULL DEFAULT '',
    ip_hash TEXT NOT NULL DEFAULT '',
    day TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS downloads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    platform TEXT NOT NULL,
    quality TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    day TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pv_day ON pageviews(day);
CREATE INDEX IF NOT EXISTS idx_dl_day ON downloads(day);
"""


def _connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with _connect() as conn:
        conn.executescript(SCHEMA)


def _today():
    return date.today().isoformat()


def _now():
    return datetime.now(timezone.utc).isoformat()


def _hash_ip(ip):
    if not ip:
        return ""
    return hashlib.sha256(ip.encode("utf-8")).hexdigest()[:16]


def track_pageview(page, referrer, user_agent, ip):
    with _connect() as conn:
        conn.execute(
            "INSERT INTO pageviews (ts, page, referrer, user_agent, ip_hash, day)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (_now(), page or "/", referrer or "", (user_agent or "")[:200],
             _hash_ip(ip), _today()),
        )


def track_download(platform, quality, kind, status):
    with _connect() as conn:
        conn.execute(
            "INSERT INTO downloads (ts, platform, quality, kind, status, day)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (_now(), platform or "Any Site", quality or "", kind or "video",
             status, _today()),
        )


def get_stats():
    """Totals for the Admin Dashboard."""
    today = _today()
    week_start = (date.today() - timedelta(days=6)).isoformat()
    with _connect() as conn:
        total_visitors = conn.execute(
            "SELECT COUNT(DISTINCT ip_hash || day) FROM pageviews").fetchone()[0]
        total_pageviews = conn.execute(
            "SELECT COUNT(*) FROM pageviews").fetchone()[0]
        visitors_today = conn.execute(
            "SELECT COUNT(DISTINCT ip_hash) FROM pageviews WHERE day = ?",
            (today,)).fetchone()[0]
        total_downloads = conn.execute(
            "SELECT COUNT(*) FROM downloads WHERE status = 'done'").fetchone()[0]
        downloads_today = conn.execute(
            "SELECT COUNT(*) FROM downloads WHERE status = 'done' AND day = ?",
            (today,)).fetchone()[0]

        # Per-day visitors + downloads for the last 7 days (chart).
        per_day = []
        for i in range(6, -1, -1):
            d = (date.today() - timedelta(days=i)).isoformat()
            v = conn.execute(
                "SELECT COUNT(DISTINCT ip_hash) FROM pageviews WHERE day = ?",
                (d,)).fetchone()[0]
            dl = conn.execute(
                "SELECT COUNT(*) FROM downloads WHERE status = 'done' AND day = ?",
                (d,)).fetchone()[0]
            per_day.append({"day": d, "label": _day_label(d), "visitors": v,
                            "downloads": dl})

        top_referrers = [
            {"referrer": r["referrer"] or "(direct)", "count": r["c"]}
            for r in conn.execute(
                "SELECT referrer, COUNT(*) c FROM pageviews"
                " WHERE day >= ? GROUP BY referrer ORDER BY c DESC LIMIT 5",
                (week_start,)).fetchall()
        ]
        top_pages = [
            {"page": r["page"], "count": r["c"]}
            for r in conn.execute(
                "SELECT page, COUNT(*) c FROM pageviews"
                " WHERE day >= ? GROUP BY page ORDER BY c DESC LIMIT 5",
                (week_start,)).fetchall()
        ]
        recent = [
            {"time": r["ts"], "platform": r["platform"],
             "quality": r["quality"], "status": r["status"]}
            for r in conn.execute(
                "SELECT ts, platform, quality, status FROM downloads"
                " ORDER BY id DESC LIMIT 10").fetchall()
        ]
    return {
        "total_visitors": total_visitors,
        "total_pageviews": total_pageviews,
        "visitors_today": visitors_today,
        "total_downloads": total_downloads,
        "downloads_today": downloads_today,
        "per_day": per_day,
        "top_referrers": top_referrers,
        "top_pages": top_pages,
        "recent_downloads": recent,
    }


def _day_label(iso_day):
    dt = date.fromisoformat(iso_day)
    return dt.strftime("%a")
