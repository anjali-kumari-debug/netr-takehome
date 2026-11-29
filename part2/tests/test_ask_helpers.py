"""TEST HELPER ONLY (not production logic): stand-ins for checks.py so the ask-box can be
tested before checks.py exists.

`populate_cell_status` derives a plausible cell_status from what the fixture crawl recorded:
  - page 1 total == 0                  -> empty
  - some page task gave_up             -> first_screen_only (measured_max_position = contiguous rows)
  - otherwise                          -> complete (measured_max_position = total)
and records the known duplicate store (S07 -> S03) in store_aliases. It hardcodes that alias,
which is acceptable ONLY because this is a test helper; real detection lives in checks.py.

`fake_metrics` installs deterministic fakes on netr.metrics for tools that wrap it.
"""
from __future__ import annotations

import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

PART2 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PART2))
sys.path.insert(0, str(PART2 / "tests" / "fixtures"))

from netr.db import connect  # noqa: E402

TEST_ALIAS = ("S07", "S03")  # test-helper knowledge, see module docstring


def populate_cell_status(path: str) -> None:
    conn = connect(path)
    ts = "2026-11-15T00:00:00+00:00"
    conn.execute("DELETE FROM cell_status")
    conn.execute("DELETE FROM store_aliases")
    stores = [r[0] for r in conn.execute("SELECT store_id FROM stores")]
    kws = [r[0] for r in conn.execute("SELECT keyword FROM keywords")]
    days = [r[0] for r in conn.execute("SELECT day FROM crawl_days")]
    for s in stores:
        for k in kws:
            for d in days:
                p1 = conn.execute("SELECT total FROM pages WHERE store_id=? AND keyword=? AND day=? AND page=1",
                                  (s, k, d)).fetchone()
                if p1 is None:
                    conn.execute("INSERT INTO cell_status VALUES (?,?,?,?,?,?,?,?,?,?)",
                                 (s, k, d, "unmeasured", None, None, 0, 0, "page 1 never accepted", ts))
                    continue
                total = p1[0]
                npages = max(1, -(-total // 8))
                ok = conn.execute("SELECT COUNT(*) FROM pages WHERE store_id=? AND keyword=? AND day=?",
                                  (s, k, d)).fetchone()[0]
                if total == 0:
                    conn.execute("INSERT INTO cell_status VALUES (?,?,?,?,?,?,?,?,?,?)",
                                 (s, k, d, "empty", 0, 1, 1, 0, "measured, no results", ts))
                elif ok < npages:
                    nrows = conn.execute("SELECT COUNT(*) FROM serp_rows WHERE store_id=? AND keyword=? AND day=?",
                                         (s, k, d)).fetchone()[0]
                    conn.execute("INSERT INTO cell_status VALUES (?,?,?,?,?,?,?,?,?,?)",
                                 (s, k, d, "first_screen_only", total, npages, ok, nrows,
                                  f"pages {ok + 1}-{npages} failed with HTTP 502; positions {nrows + 1}-{total} not measured", ts))
                else:
                    conn.execute("INSERT INTO cell_status VALUES (?,?,?,?,?,?,?,?,?,?)",
                                 (s, k, d, "complete", total, npages, ok, total, "all pages fetched", ts))
    conn.execute("INSERT INTO store_aliases VALUES (?,?,?,?)",
                 (TEST_ALIAS[0], TEST_ALIAS[1], "test helper alias", ts))
    conn.commit()
    conn.close()


@pytest.fixture(scope="session")
def fixture_db(tmp_path_factory) -> str:
    """A fixture crawl DB with test-helper cell_status. Built once per session."""
    from make_fixture_db import build
    base = tmp_path_factory.mktemp("askdb") / "fixture.db"
    build(str(base))
    populate_cell_status(str(base))
    # checkpoint WAL so a read-only connection sees everything
    c = sqlite3.connect(str(base))
    c.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    c.close()
    return str(base)


@pytest.fixture()
def ro(fixture_db):
    conn = connect(fixture_db, readonly=True)
    yield conn
    conn.close()


@pytest.fixture()
def rw_copy(fixture_db, tmp_path):
    p = tmp_path / "copy.db"
    shutil.copy(fixture_db, p)
    return str(p)


@pytest.fixture()
def fake_metrics(monkeypatch):
    """Deterministic fakes for netr.metrics (values shaped like CONTRACT §4)."""
    from netr import metrics
    calls = []

    def rec(name, value):
        def f(*a, **k):
            calls.append((name, k))
            return value(*a, **k) if callable(value) else value
        return f

    monkeypatch.setattr(metrics, "trend", rec("trend", lambda conn, metric, **k: {
        "latest_day": "2026-11-14", "latest": 0.24305555555555558 if metric == "organic" else 0.0,
        "prior7": 0.3561, "delta_pp": -11.3, "coverage_latest": 1.0}))
    monkeypatch.setattr(metrics, "share", rec("share", lambda conn, metric, **k: {
        "value": None if k.get("keyword") == "matcha powder" and k.get("city") == "Pune" else 0.41,
        "coverage": 1.0, "n_cells": 0 if k.get("keyword") == "matcha powder" else 70,
        "day_from": k.get("day_from"), "day_to": k.get("day_to")}))
    monkeypatch.setattr(metrics, "daily_series", rec("daily_series", lambda conn, metric, **k: [
        {"day": "2026-11-13", "value": 0.25, "coverage": 1.0}, {"day": "2026-11-14", "value": None, "coverage": 0.0}]))
    monkeypatch.setattr(metrics, "losses", rec("losses", [{
        "keyword": "protein bar", "city": "Bengaluru", "store_id": None, "store_name": None, "latest": 0.22,
        "prior7": 0.33, "baseline": 0.4083333333333333, "now": 0.24305555555555558, "since": "2026-11-11",
        "delta_pp": -16.527777777777775, "monthly_searches": 92000, "impact": -15205.555555555553,
        "causes": [{"type": "competitor", "text": "Brawn took both ad slots since 2026-11-11", "brand": "Brawn",
                    "since": "2026-11-11"}],
        "stores": [{"store_id": "S04", "store_name": "Whitefield", "baseline": 0.5, "now": 0.25, "delta_pp": -25.0}]}]))
    monkeypatch.setattr(metrics, "competitor_shifts", rec("competitor_shifts", [{
        "brand": "Brawn", "keyword": "protein bar", "city": "Bengaluru", "metric": "sponsored", "baseline": 0.2,
        "now": 1.0, "delta_pp": 80.0, "since": "2026-11-11"}]))
    monkeypatch.setattr(metrics, "stock_alerts", rec("stock_alerts", [{
        "product_id": "P001", "title": "Peakfuel Chocolate Protein Bar Small", "store_id": "S04",
        "store_name": "Whitefield", "city": "Bengaluru", "oos_since": "2026-11-11", "days_oos": 4,
        "prior_in_stock_rate": 1.0, "keywords": ["protein bar", "energy bar"]}]))
    return calls
