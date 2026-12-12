from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

from .config import CACHE_VERSION, log


def _ensure_column(conn, table, definition):
    name = definition.split()[0]
    columns = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if name not in columns:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {definition}")


def init_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS price_cache (
            key TEXT PRIMARY KEY,
            kind TEXT, origin TEXT, dest TEXT, d1 TEXT, d2 TEXT,
            price REAL, n_results INTEGER, detail TEXT,
            prev_price REAL, prev_fetched_at TEXT,
            fetched_at TEXT
        );
        CREATE TABLE IF NOT EXISTS price_history (
            key TEXT, price REAL, fetched_at TEXT
        );
        CREATE INDEX IF NOT EXISTS ph_key ON price_history(key);
        CREATE TABLE IF NOT EXISTS itinerary_history (
            run_ts TEXT, itin_key TEXT, kind TEXT, label TEXT,
            airfare REAL, transfers REAL, total REAL
        );
        CREATE INDEX IF NOT EXISTS ih_run ON itinerary_history(run_ts);
        CREATE TABLE IF NOT EXISTS runs (
            run_ts TEXT PRIMARY KEY, fetched INTEGER, cached INTEGER,
            failed INTEGER, note TEXT
        );
        CREATE TABLE IF NOT EXISTS state (
            key TEXT PRIMARY KEY, value TEXT
        );
        CREATE TABLE IF NOT EXISTS skyscanner_prices (
            key TEXT PRIMARY KEY,
            origin TEXT, dest TEXT, d1 TEXT, d2 TEXT,
            total_results INTEGER, deals_json TEXT,
            fetched_at TEXT, adults INTEGER, currency TEXT
        );
        CREATE TABLE IF NOT EXISTS skyscanner_attempts (
            key TEXT PRIMARY KEY, last_attempt_at TEXT,
            last_success_at TEXT, last_error TEXT
        );
        """
    )
    _ensure_column(conn, "price_cache", "last_attempt_at TEXT")
    _ensure_column(conn, "price_cache", "last_error TEXT")
    _ensure_column(conn, "skyscanner_prices", "adults INTEGER")
    _ensure_column(conn, "skyscanner_prices", "currency TEXT")
    conn.execute(
        "DELETE FROM itinerary_history WHERE rowid NOT IN "
        "(SELECT MIN(rowid) FROM itinerary_history GROUP BY run_ts, itin_key)"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ih_run_key "
        "ON itinerary_history(run_ts, itin_key)"
    )
    conn.commit()
    return conn


def compact_db(conn: sqlite3.Connection, cfg: dict) -> dict[str, int]:
    """Prune expired/legacy rows, strip unused Skyscanner deeplink URLs,
    deduplicate unchanged price_history points, and VACUUM freed space so
    flights.db stays well below GitHub's 100 MB file size limit."""
    hist_cfg = cfg.get("history", {})
    retention_days = hist_cfg.get("retention_days", 180)
    price_history_days = hist_cfg.get("price_history_days", 30)
    now = datetime.now(UTC)
    retention_cutoff = (now - timedelta(days=retention_days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    price_cutoff = (now - timedelta(days=price_history_days)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    v_prefix = f"v{CACHE_VERSION}|%"
    ss_prefix = f"v{CACHE_VERSION}_%"

    stats = {
        "ss_links_stripped": 0,
        "legacy_deleted": 0,
        "history_pruned": 0,
        "vacuumed": 0,
    }

    # 1. Strip unused agent deeplink URLs from stored Skyscanner deals (never rendered,
    #    ~70% of deals_json payload) and compact JSON whitespace.
    rows_with_links = conn.execute(
        "SELECT key, deals_json FROM skyscanner_prices WHERE deals_json LIKE ?",
        ('%"link"%',),
    ).fetchall()
    for key, deals_json in rows_with_links:
        try:
            deals = json.loads(deals_json)
        except (TypeError, ValueError):
            continue
        if not isinstance(deals, list):
            continue
        changed = False
        for deal in deals:
            if isinstance(deal, dict) and "link" in deal:
                deal.pop("link", None)
                changed = True
        if changed:
            conn.execute(
                "UPDATE skyscanner_prices SET deals_json=? WHERE key=?",
                (json.dumps(deals, ensure_ascii=False, separators=(",", ":")), key),
            )
            stats["ss_links_stripped"] += 1

    # 2. Drop dead rows from superseded cache versions.
    for sql, param in (
        ("DELETE FROM price_cache WHERE key NOT LIKE ?", v_prefix),
        ("DELETE FROM price_history WHERE key NOT LIKE ?", v_prefix),
        ("DELETE FROM skyscanner_prices WHERE key NOT LIKE ?", ss_prefix),
        ("DELETE FROM skyscanner_attempts WHERE key NOT LIKE ?", ss_prefix),
    ):
        cur = conn.execute(sql, (param,))
        stats["legacy_deleted"] += max(cur.rowcount, 0)

    # 3. Enforce retention windows before deduplicating so the first retained
    #    entry in the window is never dropped against an expired row.
    for sql, param in (
        ("DELETE FROM price_history WHERE fetched_at<?", price_cutoff),
        ("DELETE FROM itinerary_history WHERE run_ts<?", retention_cutoff),
        ("DELETE FROM runs WHERE run_ts<?", retention_cutoff),
    ):
        cur = conn.execute(sql, (param,))
        stats["history_pruned"] += max(cur.rowcount, 0)

    # 4. Deduplicate consecutive unchanged price_history entries per key.
    cur = conn.execute(
        """
        DELETE FROM price_history WHERE rowid IN (
            SELECT rowid FROM (
                SELECT rowid, price,
                       LAG(price) OVER (PARTITION BY key ORDER BY fetched_at, rowid) AS prev_price
                FROM price_history
            )
            WHERE prev_price IS NOT NULL AND price = prev_price
        )
        """
    )
    stats["history_pruned"] += max(cur.rowcount, 0)

    conn.commit()

    freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
    if (
        freelist > 0
        or stats["ss_links_stripped"]
        or stats["legacy_deleted"]
        or stats["history_pruned"]
    ):
        conn.execute("VACUUM")
        stats["vacuumed"] = 1
        log.info(
            "compacted db: stripped %d SS link rows, deleted %d legacy rows, "
            "pruned %d history rows, vacuumed (freelist was %d pages)",
            stats["ss_links_stripped"],
            stats["legacy_deleted"],
            stats["history_pruned"],
            freelist,
        )
    return stats
