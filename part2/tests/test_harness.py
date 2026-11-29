"""Fast tests of the verification harness itself (no network, no crawler).

A verifier that has never been seen to fail proves nothing, so each check in
scripts/chaos_restart.verify is fed a correct DB (PASS) and a corrupted copy (specific FAIL).
"""
from __future__ import annotations

import shutil
import sqlite3

import pytest

import variant_mock as vm
from conftest import load_script

from fixtures.make_fixture_db import build

cr = load_script("chaos_restart")
cmp_ = load_script("compare_dbs")


# ---------------------------------------------------------------- compare_dbs

def _tiny_db(path, price=85.0, status="done", extra_row=False):
    from netr.db import connect, init_db
    conn = connect(str(path))
    init_db(conn)
    ts = "2026-11-29T00:00:00+00:00"
    conn.execute("INSERT INTO raw_pages(run_id,store_id,keyword,day,page,http_status,body,error,accepted,latency_ms,fetched_at)"
                 " VALUES (1,'S01','oats','2026-11-01',1,200,'{}',NULL,1,5,?)", (ts,))
    conn.execute("INSERT INTO pages VALUES ('S01','oats','2026-11-01',1,1,2,0,'S01','oats','2026-11-01',1,2,?)", (ts,))
    rows = [("S01", "oats", "2026-11-01", 1, 1, "P001", "A", "Peakfuel", price, 95.0, 1, 1),
            ("S01", "oats", "2026-11-01", 2, 1, "P002", "B", "Brawn", 50.0, 50.0, 0, 0)]
    if extra_row:
        rows.append(("S01", "oats", "2026-11-01", 3, 1, "P003", "C", "Brawn", 50.0, 50.0, 1, 0))
    conn.executemany("INSERT INTO serp_rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.execute("INSERT INTO tasks VALUES ('S01','oats','2026-11-01',1,?,0,NULL,?)", (status, ts))
    conn.commit()
    conn.close()
    return str(path)


def test_compare_identical_ignores_timestamps_and_raw_ids(tmp_path, capsys):
    a = _tiny_db(tmp_path / "a.db")
    b = _tiny_db(tmp_path / "b.db")
    conn = sqlite3.connect(b)
    conn.execute("UPDATE pages SET fetched_at='later', raw_page_id=raw_page_id")
    conn.execute("UPDATE tasks SET attempts=3, updated_at='later'")
    conn.commit()
    conn.close()
    assert cmp_.identical(cmp_.compare(a, b))
    assert cmp_.main([a, b]) == 0
    assert "IDENTICAL" in capsys.readouterr().out


def test_compare_reports_changed_missing_and_status(tmp_path, capsys):
    a = _tiny_db(tmp_path / "a.db")
    b = _tiny_db(tmp_path / "b.db", price=80.0, status="gave_up", extra_row=True)
    diffs = {d["table"]: d for d in cmp_.compare(a, b)}
    assert [k for k, *_ in diffs["serp_rows"]["changed"]] == [("S01", "oats", "2026-11-01", 1)]
    assert diffs["serp_rows"]["only_b"] == [("S01", "oats", "2026-11-01", 3)]
    assert diffs["tasks"]["changed"] == [(("S01", "oats", "2026-11-01", 1), ("done",), ("gave_up",))]
    assert not diffs["pages"]["changed"]
    assert cmp_.main([a, b]) == 1
    out = capsys.readouterr().out
    assert "price: 85.0 -> 80.0" in out and "status: 'done' -> 'gave_up'" in out and "DIFFERENT" in out


def test_compare_missing_file(tmp_path):
    a = _tiny_db(tmp_path / "a.db")
    assert cmp_.main([a, str(tmp_path / "nope.db")]) == 2


# ---------------------------------------------------------------- variant mutations (in-process)

def test_variants_are_isolated():
    a, b = vm.load("alias2"), vm.load("default")
    assert "S13" in vm.store_ids(a) and "S13" not in vm.store_ids(b)
    assert b._C["alias"] == {"S07": "S03"}


def test_variant_ground_truth():
    m = vm.load("moved")
    assert vm.source_store(m, "S08", "2026-11-06") == "S11"
    assert vm.expected_status(m, "S09", "oats", "2026-11-06") == "suspect"
    assert vm.expected_status(m, "S08", "oats", "2026-11-07") == "complete"

    m = vm.load("alias2")
    assert m.serp("S13", "oats", "2026-11-01") == m.serp("S10", "oats", "2026-11-01")
    assert vm.expected_aliases(m) == {"S07": "S03", "S13": "S10"}

    m = vm.load("badday2")
    assert vm.expected_status(m, "S08", "oats", "2026-11-03") == "first_screen_only"
    assert vm.expected_status(m, "S01", "oats", "2026-11-09") == "complete"  # default outage moved away
    assert vm.expected_status(m, "S08", "matcha powder", "2026-11-03") == "empty"

    m = vm.load("empty2")
    assert m.serp("S10", "oats", "2026-11-01") == []
    assert vm.expected_status(m, "S12", "oats", "2026-11-01") == "empty"
    assert vm.expected_status(m, "S01", "oats", "2026-11-01") == "complete"


def test_default_variant_matches_oracle():
    from evals import oracle
    m = vm.load("default")
    for s in vm.store_ids(m):
        for kw in ("oats", "matcha powder", "protein bar"):
            for d in ("2026-11-08", "2026-11-09"):
                assert vm.expected_status(m, s, kw, d) == oracle.expected_status(s, kw, d)


# ---------------------------------------------------------------- verifier vs fixture DBs

DAYS = ["2026-11-08", "2026-11-09"]


@pytest.fixture(scope="module")
def fixture_dbs(tmp_path_factory):
    d = tmp_path_factory.mktemp("fx")
    out = {}
    for variant in ("default", "moved"):
        p = str(d / ("%s.db" % variant))
        build(p, variant)
        conn = sqlite3.connect(p)  # restrict to the verification scope (fixture builds all 14 days)
        keep = DAYS if variant == "default" else ["2026-11-06"]
        q = ",".join("?" * len(keep))
        for t in ("crawl_days", "tasks", "pages", "serp_rows", "raw_pages"):
            conn.execute("DELETE FROM %s WHERE day NOT IN (%s)" % (t, q), keep)
        conn.commit()
        conn.close()
        out[variant] = (p, keep)
    return out


def _verify(path, variant, days, snaps=()):
    checks = cr.verify(path, vm.load(variant), vm, days, list(snaps))
    return {c.name: c for c in checks}


def _copy(fixture_dbs, tmp_path, variant="default"):
    src, days = fixture_dbs[variant]
    dst = str(tmp_path / "x.db")
    shutil.copy(src, dst)
    return dst, days


@pytest.mark.parametrize("variant", ["default", "moved"])
def test_verifier_passes_on_correct_db(fixture_dbs, variant):
    p, days = fixture_dbs[variant]
    res = _verify(p, variant, days)
    failed = [(c.name, c.detail, c.examples) for c in res.values() if c.ok is False]
    assert not failed


def _failed(res):
    return {n for n, c in res.items() if c.ok is False}


def test_verifier_catches_wrong_price(fixture_dbs, tmp_path):
    p, days = _copy(fixture_dbs, tmp_path)
    conn = sqlite3.connect(p)
    conn.execute("UPDATE serp_rows SET price = price + 1 WHERE rowid = (SELECT MIN(rowid) FROM serp_rows)")
    conn.commit()
    assert _failed(_verify(p, "default", days)) == {"(b) every done page == quickshelf_mock.serp() ground truth"}


def test_verifier_catches_gave_up_on_fetchable(fixture_dbs, tmp_path):
    p, days = _copy(fixture_dbs, tmp_path)
    conn = sqlite3.connect(p)
    conn.execute("UPDATE tasks SET status='gave_up' WHERE store_id='S03' AND keyword='oats' AND day=? AND page=3", (DAYS[0],))
    conn.execute("DELETE FROM serp_rows WHERE store_id='S03' AND keyword='oats' AND day=? AND page=3", (DAYS[0],))
    conn.execute("DELETE FROM pages WHERE store_id='S03' AND keyword='oats' AND day=? AND page=3", (DAYS[0],))
    conn.execute("UPDATE raw_pages SET accepted=0, error='http_500' WHERE store_id='S03' AND keyword='oats' AND day=? AND page=3", (DAYS[0],))
    conn.commit()
    assert _failed(_verify(p, "default", days)) == {"(d) gave_up == genuinely unfetchable tasks"}


def test_verifier_catches_double_accept(fixture_dbs, tmp_path):
    p, days = _copy(fixture_dbs, tmp_path)
    conn = sqlite3.connect(p)
    conn.execute("INSERT INTO raw_pages(run_id,store_id,keyword,day,page,http_status,body,error,accepted,latency_ms,fetched_at)"
                 " SELECT run_id,store_id,keyword,day,page,http_status,body,error,accepted,latency_ms,fetched_at"
                 " FROM raw_pages WHERE accepted=1 LIMIT 1")
    conn.commit()
    assert _failed(_verify(p, "default", days)) == {"(c) exactly one accepted raw page per done task"}


def test_verifier_catches_refetch_after_kill(fixture_dbs, tmp_path):
    p, days = _copy(fixture_dbs, tmp_path)
    conn = sqlite3.connect(p)
    k = conn.execute("SELECT store_id,keyword,day,page FROM tasks WHERE status='done' LIMIT 1").fetchone()
    snap = cr.snapshot(p, 1)
    # a failed (unaccepted) re-attempt on an already-done task after the kill
    conn.execute("INSERT INTO raw_pages(run_id,store_id,keyword,day,page,http_status,body,error,accepted,latency_ms,fetched_at)"
                 " VALUES (2,?,?,?,?,500,'{}','http_500',0,5,'t')", tuple(k))
    conn.commit()
    res = _verify(p, "default", days, [snap])
    assert _failed(res) == {"(c) nothing done before a kill was fetched again"}


def test_verifier_catches_pending_and_missing_tasks(fixture_dbs, tmp_path):
    p, days = _copy(fixture_dbs, tmp_path)
    conn = sqlite3.connect(p)
    conn.execute("UPDATE tasks SET status='in_flight' WHERE store_id='S01' AND keyword='oats' AND day=? AND page=1", (DAYS[0],))
    conn.execute("DELETE FROM tasks WHERE store_id='S02' AND keyword='oats' AND day=? AND page=3", (DAYS[0],))
    conn.commit()
    f = _failed(_verify(p, "default", days))
    assert {"(a) every task is done or gave_up", "(a) task set == pages implied by the data"} <= f


def test_verifier_catches_echo_store_data_under_wrong_variant(fixture_dbs):
    # moved-variant data checked against default truth: S08/S09 on 11-06 hold S11's rows -> (b) fails
    p, days = fixture_dbs["moved"]
    assert "(b) every done page == quickshelf_mock.serp() ground truth" in _failed(_verify(p, "default", days))


def test_expand_days():
    assert cr.expand_days("2026-11-08..2026-11-10") == ["2026-11-08", "2026-11-09", "2026-11-10"]
    assert cr.expand_days("2026-11-08..2026-11-08") == ["2026-11-08"]
    assert cr.expand_days(None) is None
