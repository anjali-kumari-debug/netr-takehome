"""Generic detection: product code must catch faults it was never told about.

Each variant mock (tests/variant_mock.py) changes the platform's hidden behaviour in a way the shipped
seed does not; the same unchanged crawler + checks must classify it correctly. Live: spawns the mock.

    pytest -m live tests/test_variants.py          (~5 min; probes alone: -k probe, ~5 s)
"""
from __future__ import annotations

import sqlite3
import time

import httpx
import pytest

import variant_mock as vm
from conftest import load_script, mock_server, run_checks, run_crawl

pytestmark = pytest.mark.live
cr = load_script("chaos_restart")


def _search(base, store, kw, day, page=1, want=200, tries=60):
    """GET /v1/search until a response with status `want` (and `total` if 200); 429/500/soft-empty are random."""
    last = None
    with httpx.Client(base_url=base, timeout=10) as c:
        for _ in range(tries):
            r = c.get("/v1/search", params={"store": store, "keyword": kw, "day": day, "page": page})
            last = r
            if r.status_code == want and (want != 200 or "total" in r.json()):
                return r
            if r.status_code == 429:
                time.sleep(float(r.headers.get("Retry-After", 1)))
    raise AssertionError("never got %s for %s: last %s %s" % (want, (store, kw, day, page), last.status_code, last.text[:200]))


# ---------------------------------------------------------------- probes (no crawler needed)

def test_probe_moved_echoes_other_store():
    with mock_server(variant="moved") as base:
        j = _search(base, "S08", "oats", "2026-11-06").json()
        assert j["store_id"] == "S11"
        m = vm.load("default")
        assert j["results"] == m.serp("S11", "oats", "2026-11-06")[:8]
        assert _search(base, "S08", "oats", "2026-11-07").json()["store_id"] == "S08"


def test_probe_alias2_lists_new_store_with_s10_data():
    with mock_server(variant="alias2") as base:
        stores = None
        for _ in range(20):
            r = httpx.get(base + "/v1/stores", timeout=5)
            if r.status_code == 200:
                stores = {s["store_id"]: s for s in r.json()["stores"]}
                break
            time.sleep(1)
        assert stores and "S13" in stores and stores["S13"]["city"] == "Pune"
        assert (stores["S13"]["lat"], stores["S13"]["lng"]) == (stores["S10"]["lat"], stores["S10"]["lng"])
        a = _search(base, "S13", "oats", "2026-11-01").json()
        b = _search(base, "S10", "oats", "2026-11-01").json()
        assert a["store_id"] == "S13" and a["results"] == b["results"] and a["total"] == b["total"]


def test_probe_badday2_depth_outage_in_pune():
    with mock_server(variant="badday2") as base:
        _search(base, "S08", "oats", "2026-11-03", page=2, want=502)
        assert _search(base, "S08", "oats", "2026-11-03", page=1).json()["total"] > 8
        assert _search(base, "S01", "oats", "2026-11-09", page=2).json()["page"] == 2  # old outage gone


def test_probe_empty2():
    with mock_server(variant="empty2") as base:
        j = _search(base, "S12", "oats", "2026-11-01").json()
        assert j["total"] == 0 and j["results"] == []
        assert _search(base, "S01", "oats", "2026-11-01").json()["total"] > 0


# ---------------------------------------------------------------- end to end (crawler + checks)

def _crawl_and_check(variant, tmp_path):
    days = vm.VARIANT_DAYS[variant]
    db = str(tmp_path / ("%s.db" % variant))
    with mock_server(variant=variant) as base:
        run_crawl(db, base, days)
    run_checks(db)
    m = vm.load(variant)
    failed = [(c.name, c.detail, c.examples) for c in cr.verify(db, m, vm, days) if c.ok is False]
    assert not failed, failed
    conn = sqlite3.connect(db)
    cells = {(r[0], r[1], r[2]): r[3] for r in conn.execute("SELECT store_id, keyword, day, status FROM cell_status")}
    aliases = {r[0]: r[1] for r in conn.execute("SELECT store_id, canonical_store_id FROM store_aliases")}
    conn.close()
    expected = {(s, kw, d): vm.expected_status(m, s, kw, d) for s in vm.store_ids(m) for kw in m.KEYWORDS for d in days}
    assert len(cells) == len(expected), "cell_status must have one row per store x keyword x day"
    wrong = sorted((k, cells.get(k), v) for k, v in expected.items() if cells.get(k) != v)
    assert not wrong, "%d cells misclassified, e.g. %s" % (len(wrong), wrong[:5])
    return m, days, cells, aliases


def test_moved_cells_are_suspect(tmp_path):
    m, days, cells, _ = _crawl_and_check("moved", tmp_path)
    mv = m._C["moved"]
    for s in mv["stores"]:
        for kw in m.KEYWORDS:
            assert cells[(s, kw, mv["day"])] == "suspect"
    assert cells[(mv["to"], "oats", mv["day"])] == "complete"


def test_alias2_detected(tmp_path):
    _, _, _, aliases = _crawl_and_check("alias2", tmp_path)
    assert aliases == {"S07": "S03", "S13": "S10"}


def test_badday2_first_screen_only(tmp_path):
    m, days, cells, _ = _crawl_and_check("badday2", tmp_path)
    d = m._C["bad_day"]
    for s in m._C["bad_stores"]:
        assert cells[(s, "oats", d)] == "first_screen_only"
    assert all(v != "first_screen_only" for (s, _, _), v in cells.items() if s not in m._C["bad_stores"])


def test_empty2_is_empty_not_unmeasured(tmp_path):
    m, days, cells, _ = _crawl_and_check("empty2", tmp_path)
    for s in vm.store_ids(m):
        city = next(x[2] for x in m.STORES if x[0] == s)
        assert cells[(s, "oats", days[0])] == ("empty" if city == "Pune" else "complete")
