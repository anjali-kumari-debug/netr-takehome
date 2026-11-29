"""SQLite storage. FROZEN SCHEMA: change only via the main thread (see CONTRACT.md).

One file, WAL mode, single writer (the crawler / checks), many readers (API, ask-box).
Every crawled page is written in ONE transaction together with its task status, so a
SIGKILL can only lose in-flight requests, never half-written state.
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_DB = os.environ.get("NETR_DB", str(Path(__file__).resolve().parent.parent / "data" / "netr.db"))
BRAND = os.environ.get("NETR_BRAND", "Peakfuel")
FIRST_SCREEN = 8      # positions 1..8 are the first screen on QuickShelf
PAGE_SIZE = 8         # documented page size

SCHEMA = """
CREATE TABLE IF NOT EXISTS stores (
  store_id   TEXT PRIMARY KEY,
  name       TEXT NOT NULL,
  city       TEXT NOT NULL,
  lat        REAL,
  lng        REAL,
  fetched_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS keywords (
  keyword          TEXT PRIMARY KEY,
  monthly_searches INTEGER NOT NULL,
  fetched_at       TEXT NOT NULL
);

-- The set of days the crawl targets (from CLI/config). Checks use it to know what was EXPECTED.
CREATE TABLE IF NOT EXISTS crawl_days (
  day TEXT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS runs (
  run_id      INTEGER PRIMARY KEY AUTOINCREMENT,
  started_at  TEXT NOT NULL,
  finished_at TEXT,
  base_url    TEXT NOT NULL,
  args_json   TEXT,
  status      TEXT NOT NULL DEFAULT 'running'   -- running | finished | interrupted
);

-- Work queue. One row per page to fetch. Page 1 rows are seeded; pages 2..n are added
-- when page 1 reveals `total`.
CREATE TABLE IF NOT EXISTS tasks (
  store_id   TEXT NOT NULL,
  keyword    TEXT NOT NULL,
  day        TEXT NOT NULL,
  page       INTEGER NOT NULL,
  status     TEXT NOT NULL DEFAULT 'pending'
             CHECK (status IN ('pending','in_flight','done','gave_up')),
  attempts   INTEGER NOT NULL DEFAULT 0,      -- counted failures (429 / connection refused do not count)
  last_error TEXT,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (store_id, keyword, day, page)
);
CREATE INDEX IF NOT EXISTS ix_tasks_status ON tasks(status);

-- Append-only audit log of EVERY HTTP attempt (including failures). Never updated.
CREATE TABLE IF NOT EXISTS raw_pages (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  run_id      INTEGER,
  store_id    TEXT NOT NULL,
  keyword     TEXT NOT NULL,
  day         TEXT NOT NULL,
  page        INTEGER NOT NULL,
  http_status INTEGER,                 -- NULL when no response (timeout / connection error)
  body        TEXT,                    -- raw response body as received
  error       TEXT,                    -- NULL if accepted; else why rejected (http_500, soft_empty_no_total, timeout, ...)
  accepted    INTEGER NOT NULL DEFAULT 0,  -- 1 if this attempt was accepted into `pages`
  latency_ms  INTEGER,
  fetched_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_raw_cell ON raw_pages(store_id, keyword, day, page);

-- Accepted pages (one per task that reached status=done).
CREATE TABLE IF NOT EXISTS pages (
  store_id      TEXT NOT NULL,
  keyword       TEXT NOT NULL,
  day           TEXT NOT NULL,
  page          INTEGER NOT NULL,
  raw_page_id   INTEGER NOT NULL REFERENCES raw_pages(id),
  total         INTEGER NOT NULL,
  has_next      INTEGER NOT NULL,
  echo_store_id TEXT,
  echo_keyword  TEXT,
  echo_day      TEXT,
  echo_page     INTEGER,
  n_results     INTEGER NOT NULL,
  fetched_at    TEXT NOT NULL,
  PRIMARY KEY (store_id, keyword, day, page)
);

-- Parsed result rows, keyed by the REQUESTED store (echo mismatch is a check, not a rewrite).
CREATE TABLE IF NOT EXISTS serp_rows (
  store_id   TEXT NOT NULL,
  keyword    TEXT NOT NULL,
  day        TEXT NOT NULL,
  position   INTEGER NOT NULL,
  page       INTEGER NOT NULL,
  product_id TEXT NOT NULL,
  title      TEXT,
  brand      TEXT,
  price      REAL,
  mrp        REAL,
  in_stock   INTEGER,                  -- 1/0
  sponsored  INTEGER,                  -- 1/0
  PRIMARY KEY (store_id, keyword, day, position)
);
CREATE INDEX IF NOT EXISTS ix_rows_brand ON serp_rows(brand, day);
CREATE INDEX IF NOT EXISTS ix_rows_product ON serp_rows(product_id, store_id, day);

-- Written by checks.py. One row per expected cell (effective or not).
CREATE TABLE IF NOT EXISTS cell_status (
  store_id              TEXT NOT NULL,
  keyword               TEXT NOT NULL,
  day                   TEXT NOT NULL,
  status                TEXT NOT NULL
                        CHECK (status IN ('complete','first_screen_only','empty','unmeasured','suspect')),
  total                 INTEGER,       -- as reported by page 1 (NULL if unmeasured)
  pages_expected        INTEGER,
  pages_ok              INTEGER,
  measured_max_position INTEGER,       -- deepest position we trust (0 if none)
  reason                TEXT,          -- human-readable why (shown in trust panel)
  checked_at            TEXT NOT NULL,
  PRIMARY KEY (store_id, keyword, day)
);

-- Written by checks.py. A store whose data duplicates another store is aliased to it
-- and excluded from aggregates (counted once, under canonical_store_id).
CREATE TABLE IF NOT EXISTS store_aliases (
  store_id           TEXT PRIMARY KEY,
  canonical_store_id TEXT NOT NULL,
  evidence           TEXT NOT NULL,
  detected_at        TEXT NOT NULL
);

-- Key/value notes from checks (e.g. last_checked_at, trusted flag, summary json).
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);

-- ---------- Read views (the API and the ask-box read ONLY these + base tables) ----------
CREATE VIEW IF NOT EXISTS v_effective_stores AS
  SELECT s.* FROM stores s
  WHERE s.store_id NOT IN (SELECT store_id FROM store_aliases);

-- Cells whose FIRST SCREEN (positions 1..8) can be trusted, on effective stores only.
CREATE VIEW IF NOT EXISTS v_cells AS
  SELECT c.*, s.city, s.name AS store_name, k.monthly_searches
  FROM cell_status c
  JOIN v_effective_stores s USING (store_id)
  JOIN keywords k USING (keyword);

-- Rows we trust: within measured depth of a non-suspect, effective cell.
CREATE VIEW IF NOT EXISTS v_rows AS
  SELECT r.*, c.city, c.store_name, c.monthly_searches, c.status AS cell_status
  FROM serp_rows r
  JOIN v_cells c USING (store_id, keyword, day)
  WHERE c.status IN ('complete','first_screen_only')
    AND r.position <= c.measured_max_position;
"""


def connect(path: str | None = None, readonly: bool = False) -> sqlite3.Connection:
    path = path or DEFAULT_DB
    if readonly:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    else:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()
