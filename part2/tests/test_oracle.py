"""End to end against the real (unmodified) mock: crawl a day subset that includes the depth outage,
then prove the stored data and the checks against the independent oracle (evals/oracle.py).

    pytest -m live tests/test_oracle.py      (~3 min: 2 days, incl. 2026-11-09)
"""
from __future__ import annotations

import sqlite3

import pytest

import variant_mock as vm
from conftest import health, load_script, mock_server, run_checks, run_crawl
from evals import oracle

pytestmark = pytest.mark.live
cr = load_script("chaos_restart")
DAYS = vm.VARIANT_DAYS["default"]  # 2026-11-08, 2026-11-09 (the depth outage)


@pytest.fixture(scope="module")
def crawled(tmp_path_factory):
    db = str(tmp_path_factory.mktemp("oracle") / "netr.db")
    with mock_server() as base:
        h0 = health(base)
        summary = run_crawl(db, base, DAYS)
        h1 = health(base)
    return db, summary, h0, h1


def test_crawl_matches_ground_truth(crawled):
    db, summary, h0, h1 = crawled
    checks = cr.verify(db, oracle.mock(), vm, DAYS, health_before=h0, health_after=h1)
    cr.report(checks, "oracle crawl")
    failed = [(c.name, c.detail, c.examples) for c in checks if c.ok is False]
    assert not failed, failed
    assert isinstance(summary, dict)


def test_checks_match_oracle(crawled):
    db = crawled[0]
    run_checks(db)
    conn = sqlite3.connect(db)
    cells = {(r[0], r[1], r[2]): r[3] for r in conn.execute("SELECT store_id, keyword, day, status FROM cell_status")}
    aliases = {r[0]: r[1] for r in conn.execute("SELECT store_id, canonical_store_id FROM store_aliases")}
    conn.close()
    expected = {(s, kw, d): oracle.expected_status(s, kw, d)
                for s in oracle.stores() for kw in oracle.keywords() for d in DAYS}
    assert len(cells) == len(expected), "cell_status must have one row per store x keyword x day"
    wrong = sorted((k, cells.get(k), v) for k, v in expected.items() if cells.get(k) != v)
    assert not wrong, "%d cells misclassified (cell, got, want), e.g. %s" % (len(wrong), wrong[:5])
    assert aliases == oracle.aliases() == {"S07": "S03"}
