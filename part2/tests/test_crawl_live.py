"""Live crawler tests against the QuickShelf mock (spawned on port 8771). Slow: run with `-m live`."""
from __future__ import annotations

import importlib.util
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from netr import crawl as C

pytestmark = pytest.mark.live

PART2 = Path(__file__).resolve().parent.parent
PORT = int(os.environ.get("NETR_TEST_MOCK_PORT", "8771"))
BASE = f"http://127.0.0.1:{PORT}"
DAYS = ["2026-11-08", "2026-11-09"]
BAD_DAY = "2026-11-09"


def _load_mock():
    spec = importlib.util.spec_from_file_location("quickshelf_mock_truth", PART2 / "quickshelf_mock.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


MOCK = _load_mock()


def health() -> dict:
    with urllib.request.urlopen(BASE + "/health", timeout=5) as r:
        return json.loads(r.read())["stats"]


@pytest.fixture(scope="module")
def mock_server():
    with socket.socket() as s:
        assert s.connect_ex(("127.0.0.1", PORT)) != 0, f"port {PORT} already in use"
    p = subprocess.Popen([sys.executable, str(PART2 / "quickshelf_mock.py"), "--port", str(PORT)],
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        try:
            health()
            break
        except OSError:
            time.sleep(0.1)
    else:
        p.kill()
        pytest.fail("mock did not start")
    yield BASE
    p.terminate()
    p.wait(10)


def q(db, sql, args=()):
    c = sqlite3.connect(db)
    try:
        return c.execute(sql, args).fetchall()
    finally:
        c.close()


def norm_truth(store, kw, day, page):
    rows = MOCK.serp(store, kw, day)[(page - 1) * 8: page * 8]
    return [(r["position"], r["product_id"], r["title"], r["brand"], float(r["price"]), float(r["mrp"]),
             int(r["in_stock"]), int(r["sponsored"])) for r in rows]


def assert_matches_truth(db):
    done = q(db, "SELECT store_id, keyword, day, page FROM tasks WHERE status='done'")
    assert done
    for st, kw, d, pg in done:
        got = q(db, "SELECT position, product_id, title, brand, price, mrp, in_stock, sponsored FROM serp_rows "
                    "WHERE store_id=? AND keyword=? AND day=? AND page=? ORDER BY position", (st, kw, d, pg))
        assert got == norm_truth(st, kw, d, pg), (st, kw, d, pg)
    return len(done)


def snapshot(db):
    rows = q(db, "SELECT store_id, keyword, day, position, page, product_id, title, brand, price, mrp, in_stock, "
                 "sponsored FROM serp_rows ORDER BY 1,2,3,4")
    tasks = q(db, "SELECT store_id, keyword, day, page, status, last_error FROM tasks ORDER BY 1,2,3,4")
    pages = q(db, "SELECT store_id, keyword, day, page, total, has_next, echo_store_id, echo_keyword, echo_day, "
                  "echo_page, n_results FROM pages ORDER BY 1,2,3,4")
    return rows, tasks, pages


@pytest.fixture(scope="module")
def clean_db(mock_server, tmp_path_factory):
    db = str(tmp_path_factory.mktemp("clean") / "netr.db")
    h0 = health()
    summary = C.crawl(db, mock_server, days=DAYS)
    h1 = health()
    return db, summary, h0, h1


def test_clean_crawl_subset(clean_db):
    db, s, h0, h1 = clean_db
    assert s["status"] == "finished"
    statuses = dict(q(db, "SELECT status, COUNT(*) FROM tasks GROUP BY status"))
    assert set(statuses) <= {"done", "gave_up"}, statuses
    n_stores, n_kw = q(db, "SELECT COUNT(*) FROM stores")[0][0], q(db, "SELECT COUNT(*) FROM keywords")[0][0]
    assert q(db, "SELECT COUNT(*) FROM tasks WHERE page=1")[0][0] == n_stores * n_kw * len(DAYS)
    assert sorted(r[0] for r in q(db, "SELECT day FROM crawl_days")) == DAYS

    # gave_up: only deeper pages of the bad day, all with http_502 after max attempts
    gave_up = q(db, "SELECT store_id, keyword, day, page, attempts, last_error FROM tasks WHERE status='gave_up'")
    assert gave_up, "expected the bad day's deeper pages to fail"
    for st, kw, d, pg, att, err in gave_up:
        assert d == BAD_DAY and pg > 1 and err == "http_502" and att == 6, (st, kw, d, pg, att, err)
    # oracle (test-only use of the mock's config): exactly the deeper pages that exist for the bad stores
    bad = set(MOCK._C["bad_stores"])
    expected = {(st, kw, BAD_DAY, pg) for st in bad for kw in MOCK.KEYWORDS
                for pg in range(2, C.expected_pages(len(MOCK.serp(st, kw, BAD_DAY))) + 1)}
    assert {g[:4] for g in gave_up} == expected

    # every done page equals ground truth; exactly one accepted raw row per done page
    n_done = assert_matches_truth(db)
    assert q(db, "SELECT COUNT(*) FROM raw_pages WHERE accepted=1")[0][0] == n_done
    assert q(db, "SELECT COUNT(*) FROM (SELECT 1 FROM raw_pages WHERE accepted=1 GROUP BY store_id, keyword, day, page "
                 "HAVING COUNT(*) > 1)")[0][0] == 0
    # raw log has every search attempt (all requests except /v1/stores and /v1/keywords)
    assert q(db, "SELECT COUNT(*) FROM raw_pages")[0][0] == s["requests"] - s["list_requests"]

    # politeness: /health 429 counter barely moves
    reqs, r429 = h1["requests"] - h0["requests"], h1["429"] - h0["429"]
    assert r429 < 0.05 * reqs, (r429, reqs)
    assert q(db, "SELECT status FROM runs")[-1][0] == "finished"
    print("clean subset summary:", json.dumps(s), "health delta:", reqs, r429)


def test_rerun_is_noop(clean_db, mock_server):
    db, _, _, _ = clean_db
    before = snapshot(db)
    h0 = health()
    s = C.crawl(db, mock_server, days=DAYS)
    h1 = health()
    assert s["status"] == "finished" and s["requests"] == 2
    assert h1["requests"] - h0["requests"] == 3      # /v1/stores + /v1/keywords + the second /health
    assert snapshot(db) == before


def _spawn(db, days=DAYS):
    return subprocess.Popen([sys.executable, "-m", "netr.crawl", "--base-url", BASE, "--db", db,
                             "--days", ",".join(days)], cwd=PART2, env={**os.environ, "PYTHONUNBUFFERED": "1"}, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)


def test_sigkill_then_resume_matches_clean_run(clean_db, tmp_path):
    clean, _, _, _ = clean_db
    db = str(tmp_path / "killed.db")
    p = _spawn(db)
    time.sleep(3.0)
    p.send_signal(signal.SIGKILL)
    p.wait(10)
    out1 = p.stdout.read()
    assert "fresh crawl:" in out1, out1
    done_before = set(q(db, "SELECT store_id, keyword, day, page FROM tasks WHERE status='done'"))
    total_before = q(db, "SELECT COUNT(*) FROM tasks")[0][0]
    assert 0 < len(done_before) < total_before, "kill must land mid-crawl"
    assert q(db, "SELECT status FROM runs")[-1][0] == "running"      # killed: never got to mark it

    p2 = _spawn(db)
    out2, _ = p2.communicate(timeout=900)
    assert p2.returncode == 0, out2[-3000:]
    assert "resuming:" in out2
    assert [r[0] for r in q(db, "SELECT status FROM runs ORDER BY run_id")] == ["interrupted", "finished"]

    assert snapshot(db) == snapshot(clean)
    accepted = dict(((r[0], r[1], r[2], r[3]), r[4]) for r in q(
        db, "SELECT store_id, keyword, day, page, COUNT(*) FROM raw_pages WHERE accepted=1 GROUP BY 1,2,3,4"))
    assert all(accepted[t] == 1 for t in done_before)
    run2 = q(db, "SELECT MAX(run_id) FROM runs")[0][0]
    assert not q(db, "SELECT 1 FROM raw_pages r JOIN tasks t USING (store_id, keyword, day, page) "
                     "WHERE r.run_id=? AND r.accepted=1 AND (r.store_id, r.keyword, r.day, r.page) IN "
                     "(SELECT store_id, keyword, day, page FROM raw_pages WHERE run_id<? AND accepted=1)",
                 (run2, run2))


def test_sigterm_is_graceful(mock_server, tmp_path):
    db = str(tmp_path / "term.db")
    p = _spawn(db)
    time.sleep(2.0)
    p.send_signal(signal.SIGTERM)
    out, _ = p.communicate(timeout=30)
    assert p.returncode == 130, out
    assert "received SIGTERM" in out and "summary:" in out
    assert q(db, "SELECT status, finished_at IS NOT NULL FROM runs") == [("interrupted", 1)]
    assert q(db, "SELECT COUNT(*) FROM tasks WHERE status='in_flight'")[0][0] == 0
    assert q(db, "SELECT COUNT(*) FROM tasks WHERE status='done'")[0][0] > 0
    assert_matches_truth(db)
