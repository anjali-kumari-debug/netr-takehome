"""checks.py vs ground truth (evals/oracle.py) on the network-free fixture DBs."""
from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

PART2 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PART2))
sys.path.insert(0, str(PART2 / "evals"))

import oracle  # noqa: E402
from netr.checks import coverage_report, main, run_checks  # noqa: E402
from netr.db import connect  # noqa: E402


def _fixture_builder():
    spec = importlib.util.spec_from_file_location("make_fixture_db", PART2 / "tests" / "fixtures" / "make_fixture_db.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _build(tmp_path_factory, variant):
    path = str(tmp_path_factory.mktemp(variant) / f"{variant}.db")
    _fixture_builder().build(path, variant)
    conn = connect(path)
    report = run_checks(conn)
    return conn, report, path


@pytest.fixture(scope="module")
def default_db(tmp_path_factory):
    conn, report, path = _build(tmp_path_factory, "default")
    yield conn, report, path
    conn.close()


@pytest.fixture(scope="module")
def moved_db(tmp_path_factory):
    conn, report, path = _build(tmp_path_factory, "moved")
    yield conn, report, path
    conn.close()


def _statuses(conn):
    return {(r["store_id"], r["keyword"], r["day"]): dict(r) for r in conn.execute("SELECT * FROM cell_status")}


# ----------------------------------------------------------------------------- default fixture
def test_every_expected_cell_has_a_status(default_db):
    conn, _, _ = default_db
    n_expected = conn.execute("SELECT (SELECT count(*) FROM stores) * (SELECT count(*) FROM keywords)"
                              " * (SELECT count(*) FROM crawl_days)").fetchone()[0]
    assert len(_statuses(conn)) == n_expected


def test_alias_set_equals_oracle(default_db):
    conn, report, _ = default_db
    got = {r["store_id"]: r["canonical_store_id"] for r in conn.execute("SELECT * FROM store_aliases")}
    assert got == oracle.aliases()
    a = report["aliases"][0]
    assert "identical first screen in" in a["evidence"] and "same coordinates" in a["evidence"]


def test_cell_status_equals_oracle_for_every_cell(default_db):
    conn, _, _ = default_db
    st = _statuses(conn)
    mismatches = [(k, v["status"], oracle.expected_status(*k)) for k, v in st.items()
                  if v["status"] != oracle.expected_status(*k)]
    assert mismatches == []


def test_outage_cells_are_first_screen_only_with_depth_8(default_db):
    conn, _, _ = default_db
    cfg = oracle.mock()._C
    st = _statuses(conn)
    outage = {k: v for k, v in st.items()
              if k[2] == cfg["bad_day"] and k[0] in cfg["bad_stores"] and len(oracle.rows(*k)) > 8}
    assert len(outage) > 0
    assert {v["status"] for v in outage.values()} == {"first_screen_only"}
    assert {v["measured_max_position"] for v in outage.values()} == {8}
    r = next(iter(outage.values()))["reason"]
    assert "HTTP 502" in r and "attempts" in r and "not measured" in r


def test_empty_cells_and_complete_depth(default_db):
    conn, _, _ = default_db
    st = _statuses(conn)
    for k, v in st.items():
        n = len(oracle.rows(*k))
        if v["status"] == "empty":
            assert n == 0 and v["measured_max_position"] == 0
        if v["status"] == "complete":
            assert v["measured_max_position"] == n == v["total"]
    # matcha powder x every Pune store is empty, every day (checked via the oracle, not a hardcoded id)
    pune = [s for s, v in oracle.stores().items() if v["city"] == "Pune"]
    assert all(st[(s, "matcha powder", d)]["status"] == "empty" for s in pune for d in oracle.days())


def test_coverage_report_shape_and_trust(default_db):
    conn, report, _ = default_db
    assert report == coverage_report(conn)
    assert report["trusted"] is True
    assert report["latest_day"] == oracle.days()[-1]
    c = report["cells"]
    eff = oracle.effective_stores()
    assert c["expected"] == len(oracle.stores()) * len(oracle.keywords()) * len(oracle.days())
    assert c["effective_expected"] == len(eff) * len(oracle.keywords()) * len(oracle.days())
    assert c["complete"] + c["first_screen_only"] + c["empty"] + c["unmeasured"] + c["suspect"] == c["effective_expected"]
    exp = {"complete": 0, "first_screen_only": 0, "empty": 0}
    for s in eff:
        for kw in oracle.keywords():
            for d in oracle.days():
                exp[oracle.expected_status(s, kw, d)] += 1
    assert {k: c[k] for k in exp} == exp and c["unmeasured"] == c["suspect"] == 0
    # one depth gap, on the outage day, naming exactly the outage stores
    cfg = oracle.mock()._C
    assert len(report["gaps"]) == 1
    g = report["gaps"][0]
    assert g["kind"] == "depth" and g["day"] == cfg["bad_day"] and set(g["store_ids"]) == set(cfg["bad_stores"])
    assert "HTTP 502" in g["text"] and "pages 2–3" in g["text"] and "first screen complete" in g["text"]
    assert any("matcha powder" in n and "Pune" in n and "not a failure" in n for n in report["notes"])
    assert isinstance(report["summary"], str) and report["summary"].endswith(".")


def test_meta_written(default_db):
    conn, _, _ = default_db
    keys = {r["key"] for r in conn.execute("SELECT key FROM meta")}
    assert {"checked_at", "summary", "trusted"} <= keys


def test_run_checks_is_idempotent(default_db):
    conn, report, _ = default_db
    before = _statuses(conn)
    again = run_checks(conn)
    after = _statuses(conn)
    assert {k: v["status"] for k, v in before.items()} == {k: v["status"] for k, v in after.items()}
    assert again["aliases"] == report["aliases"]


def test_cli_prints_summary(default_db, capsys):
    _, _, path = default_db
    assert main(["--db", path]) == 0
    out = capsys.readouterr().out
    assert "trusted: True" in out and "alias" in out


# ----------------------------------------------------------------------------- synthetic faults
def _mini_db(tmp_path, pages, rows, tasks=(), stores=(("A1", "a", "X", 1.0, 1.0), ("A2", "b", "X", 2.0, 2.0))):
    conn = connect(str(tmp_path / "mini.db"))
    from netr.db import init_db
    init_db(conn)
    conn.executemany("INSERT INTO stores VALUES (?,?,?,?,?,'t')", stores)
    conn.execute("INSERT INTO keywords VALUES ('kw', 100, 't')")
    conn.execute("INSERT INTO crawl_days VALUES ('2030-01-01')")
    for i, pg in enumerate(pages):
        store, page, total, n, echo = pg
        rid = conn.execute("INSERT INTO raw_pages(store_id,keyword,day,page,http_status,accepted,fetched_at)"
                           " VALUES (?,?,?,?,200,1,'t')", (store, "kw", "2030-01-01", page)).lastrowid
        conn.execute("INSERT INTO pages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (store, "kw", "2030-01-01", page, rid, total, 0, echo, "kw", "2030-01-01", page, n, "t"))
    for store, page, pos in rows:
        conn.execute("INSERT INTO serp_rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (store, "kw", "2030-01-01", pos, page, f"P{pos}", "t", "B", 1.0, 1.0, 1, 0))
    for t in tasks:
        conn.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?)", (t[0], "kw", "2030-01-01", t[1], t[2], t[3], t[4], "t"))
    conn.commit()
    run_checks(conn)
    return {r["store_id"]: dict(r) for r in conn.execute("SELECT * FROM cell_status")}


def test_unmeasured_when_page1_gave_up(tmp_path):
    st = _mini_db(tmp_path, pages=[], rows=[], tasks=[("A1", 1, "gave_up", 6, "timeout")])
    assert st["A1"]["status"] == "unmeasured" and "timeout" in st["A1"]["reason"]
    assert st["A2"]["status"] == "unmeasured" and "never fetched" in st["A2"]["reason"]
    assert st["A1"]["measured_max_position"] == 0


def test_suspect_on_wrong_chunk_size_and_positions(tmp_path):
    st = _mini_db(tmp_path,
                  pages=[("A1", 1, 10, 7, "A1"), ("A2", 1, 5, 5, "A2")],
                  rows=[("A1", 1, p) for p in range(1, 8)] + [("A2", 1, p) for p in (1, 2, 3, 4, 6)])
    assert st["A1"]["status"] == "suspect" and "expected 8" in st["A1"]["reason"]
    assert st["A2"]["status"] == "suspect"


def test_suspect_when_pages_disagree_on_total(tmp_path):
    st = _mini_db(tmp_path,
                  pages=[("A1", 1, 10, 8, "A1"), ("A1", 2, 12, 2, "A1")],
                  rows=[("A1", 1, p) for p in range(1, 9)] + [("A1", 2, p) for p in (9, 10)])
    assert st["A1"]["status"] == "suspect" and "total" in st["A1"]["reason"]


def test_first_screen_only_depth_is_contiguous_prefix(tmp_path):
    # page 2 missing but page 3 present: trust only positions 1..8
    st = _mini_db(tmp_path,
                  pages=[("A1", 1, 20, 8, "A1"), ("A1", 3, 20, 4, "A1")],
                  rows=[("A1", 1, p) for p in range(1, 9)] + [("A1", 3, p) for p in range(17, 21)],
                  tasks=[("A1", 2, "gave_up", 6, "http_500")])
    assert st["A1"]["status"] == "first_screen_only" and st["A1"]["measured_max_position"] == 8
    assert "page 2 failed with HTTP 500 after 6 attempts" in st["A1"]["reason"]


def test_no_alias_below_min_comparable_cells(tmp_path):
    # identical first screens but only 1 comparable cell (< 20): not an alias
    _mini_db(tmp_path, pages=[("A1", 1, 3, 3, "A1"), ("A2", 1, 3, 3, "A2")],
             rows=[(s, 1, p) for s in ("A1", "A2") for p in (1, 2, 3)])
    conn = sqlite3.connect(str(tmp_path / "mini.db"))
    assert conn.execute("SELECT count(*) FROM store_aliases").fetchone()[0] == 0


# ----------------------------------------------------------------------------- moved fixture
def test_moved_cells_are_suspect(moved_db):
    conn, _, _ = moved_db
    st = _statuses(conn)
    moved = {(r["store_id"], r["keyword"], r["day"]) for r in conn.execute(
        "SELECT DISTINCT store_id, keyword, day FROM pages WHERE echo_store_id != store_id")}
    assert moved
    assert {st[k]["status"] for k in moved} == {"suspect"}
    assert all(st[k]["measured_max_position"] == 0 for k in moved)
    assert "echoed store" in st[next(iter(moved))]["reason"]
    # everything else matches the oracle
    assert all(v["status"] == oracle.expected_status(*k) for k, v in st.items() if k not in moved)


def test_moved_creates_no_false_alias(moved_db):
    conn, _, _ = moved_db
    got = {r["store_id"]: r["canonical_store_id"] for r in conn.execute("SELECT * FROM store_aliases")}
    assert got == oracle.aliases()


def test_moved_latest_day_clean_stays_trusted(moved_db):
    conn, report, _ = moved_db
    moved_days = {r[0] for r in conn.execute("SELECT DISTINCT day FROM pages WHERE echo_store_id != store_id")}
    assert report["latest_day"] not in moved_days
    assert report["trusted"] is True
    assert report["cells"]["suspect"] > 0
    sus = [g for g in report["gaps"] if g["kind"] == "suspect"]
    assert sus and {g["day"] for g in sus} == moved_days


def test_suspect_on_latest_day_makes_untrusted(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("late") / "late.db")
    _fixture_builder().build(path, "default")
    conn = connect(path)
    last = conn.execute("SELECT max(day) FROM crawl_days").fetchone()[0]
    sid = conn.execute("SELECT min(store_id) FROM stores").fetchone()[0]
    conn.execute("UPDATE pages SET echo_store_id = 'ZZZ' WHERE day = ? AND store_id = ? AND page = 1", (last, sid))
    conn.commit()
    report = run_checks(conn)
    assert report["trusted"] is False and report["latest_day"] == last
    conn.close()
