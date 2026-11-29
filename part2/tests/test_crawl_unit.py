"""Crawler unit tests: no network. A tiny fake QuickShelf runs on httpx.MockTransport."""
from __future__ import annotations

import asyncio
import json
import random
from collections import Counter

import httpx
import pytest

from netr import crawl as C
from netr import db as dbmod


# ----------------------------------------------------------------------------- validator
def _body(**kw):
    d = {"store_id": "S01", "keyword": "oats", "day": "2026-11-05", "page": 1, "has_next": False}
    d.update(kw)
    return json.dumps(d)


ROW = {"position": 1, "product_id": "P001", "title": "t", "brand": "B", "price": 10, "mrp": 12,
       "in_stock": True, "sponsored": False}


@pytest.mark.parametrize("status,body,err", [
    (500, '{"error":"internal"}', "http_500"),
    (502, '{"error":"upstream"}', "http_502"),
    (200, "<html>oops", "bad_json"),
    (200, "[1,2]", "bad_json_shape"),
    (200, _body(results=[]), "soft_empty_no_total"),            # the mock's soft failure: 200, no total
    (200, _body(total=None, results=[]), "soft_empty_no_total"),
    (200, _body(total="20", results=[ROW]), "bad_total"),
    (200, _body(total=True, results=[ROW]), "bad_total"),
    (200, _body(total=20), "bad_results"),
    (200, _body(total=20, results={}), "bad_results"),
    (200, _body(total=20, results=[]), "soft_empty_results"),    # claims results but sends none
    (200, _body(total=1, results=[{"position": "1", "product_id": "P1"}]), "bad_result_row"),
])
def test_validate_rejects(status, body, err):
    data, e = C.validate_page(status, body)
    assert data is None and e == err


def test_validate_accepts_legit_empty_and_normal():
    data, e = C.validate_page(200, _body(total=0, results=[]))
    assert e is None and data["total"] == 0
    data, e = C.validate_page(200, _body(total=20, has_next=True, results=[ROW]))
    assert e is None and data["results"][0]["product_id"] == "P001"


# ----------------------------------------------------------------------------- schedules
def test_backoff_schedule_exponential_capped_with_jitter():
    lo = C.backoff_delay(1, rng=_FixedRng(0.0))
    hi = C.backoff_delay(1, rng=_FixedRng(0.999999))
    assert lo == pytest.approx(C.BACKOFF_BASE * 0.5) and hi == pytest.approx(C.BACKOFF_BASE * 1.5, rel=1e-4)
    mids = [C.backoff_delay(a, rng=_FixedRng(0.5)) for a in range(1, 9)]
    assert mids[:4] == [0.5, 1.0, 2.0, 4.0]
    assert max(mids) == C.BACKOFF_CAP                  # capped
    r = random.Random(1)
    samples = [C.backoff_delay(3, rng=r) for _ in range(200)]
    assert min(samples) >= 1.0 and max(samples) < 3.0 and len(set(samples)) > 100   # jittered


def test_conn_pause_schedule():
    assert [C.conn_pause(n) for n in range(1, 8)] == [1, 2, 4, 8, 10, 10, 10]


def test_escalating_timeout():
    assert C.timeout_for(1, 4.0) == 4.0 and C.timeout_for(2, 4.0) == 4.0
    assert C.timeout_for(3, 4.0) == 12.0 and C.timeout_for(6, 4.0) == 12.0
    assert C.timeout_for(3, 20.0) == 20.0               # never shrinks a larger base


def test_retry_after_parsing():
    assert C.parse_retry_after("2") == 2.0 and C.parse_retry_after("0.05") == 0.05
    assert C.parse_retry_after(None) == 1.0 and C.parse_retry_after("soon") == 1.0


def test_parse_days_range_and_list():
    assert C.parse_days("2026-11-01..2026-11-03") == ["2026-11-01", "2026-11-02", "2026-11-03"]
    assert C.parse_days("2026-11-08,2026-11-09") == ["2026-11-08", "2026-11-09"]
    assert len(C.parse_days(C.DEFAULT_DAYS)) == 14


def test_default_days_env(monkeypatch):
    monkeypatch.setenv("NETR_DAYS", "2026-11-02..2026-11-03")
    assert C.default_days() == ["2026-11-02", "2026-11-03"]


class _FixedRng:
    def __init__(self, v):
        self.v = v

    def random(self):
        return self.v


# ----------------------------------------------------------------------------- DB helpers
@pytest.fixture
def conn(tmp_path):
    c = dbmod.connect(str(tmp_path / "t.db"))
    dbmod.init_db(c)
    yield c
    c.close()


def test_seeding_is_idempotent(conn):
    assert C.seed_tasks(conn, ["S1", "S2"], ["a", "b", "c"], ["d1", "d2"]) == 12
    conn.execute("UPDATE tasks SET status='done' WHERE store_id='S1'")
    conn.commit()
    assert C.seed_tasks(conn, ["S1", "S2"], ["a", "b", "c"], ["d1", "d2"]) == 0
    assert C.task_counts(conn) == Counter({"done": 6, "pending": 6})
    assert C.seed_tasks(conn, ["S1", "S2", "S3"], ["a", "b", "c"], ["d1", "d2"]) == 6   # new store -> new tasks only


def test_resume_resets_in_flight_and_stale_runs(conn):
    C.seed_tasks(conn, ["S1"], ["a", "b"], ["d1"])
    conn.execute("UPDATE tasks SET status='in_flight' WHERE keyword='a'")
    conn.execute("INSERT INTO runs(started_at, base_url, status) VALUES ('x','u','running')")
    conn.commit()
    assert C.reset_in_flight(conn) == 1
    assert C.task_counts(conn) == Counter({"pending": 2})
    assert conn.execute("SELECT status FROM runs").fetchone()[0] == "interrupted"


# ----------------------------------------------------------------------------- fake server
STORES = [{"store_id": "S1", "name": "One", "city": "X", "lat": 1.0, "lng": 2.0},
          {"store_id": "S2", "name": "Two", "city": "X", "lat": 1.0, "lng": 2.0}]
KWS = [{"keyword": "oats", "monthly_searches": 100}, {"keyword": "matcha", "monthly_searches": 10}]


def truth(store, kw, day):
    n = 0 if kw == "matcha" and store == "S2" else (20 if kw == "oats" else 5)
    return [{"position": i, "product_id": f"P{store}{kw[:2]}{i}", "title": "t", "brand": "B",
             "price": 10 + i, "mrp": 20, "in_stock": i % 3 != 0, "sponsored": i in (1, 5)} for i in range(1, n + 1)]


class Fake:
    """script: dict (store, kw, day, page) -> list of responses to emit first (then truth)."""

    def __init__(self, script=None, fail_lists=0):
        self.script = {k: list(v) for k, v in (script or {}).items()}
        self.calls = Counter()
        self.fail_lists = fail_lists

    def __call__(self, req: httpx.Request) -> httpx.Response:
        p = req.url.path
        self.calls[p] += 1
        if p in ("/v1/stores", "/v1/keywords"):
            if self.fail_lists:
                self.fail_lists -= 1
                return httpx.Response(429, json={"error": "rate_limited"}, headers={"Retry-After": "0.01"})
            return httpx.Response(200, json={"stores": STORES} if p.endswith("stores") else {"keywords": KWS})
        q = dict(req.url.params)
        key = (q["store"], q["keyword"], q["day"], int(q["page"]))
        self.calls[key] += 1
        queued = self.script.get(key)
        if queued:
            r = queued.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        rows = truth(*key[:3])
        pg = key[3]
        return httpx.Response(200, json={"store_id": key[0], "keyword": key[1], "day": key[2], "page": pg,
                                         "total": len(rows), "has_next": pg * 8 < len(rows),
                                         "results": rows[(pg - 1) * 8: pg * 8]})


def run(db, fake, days=("d1",), max_attempts=4, **kw):
    logs = []
    s = asyncio.run(C.crawl_async(db, "http://fake", list(days), rps=1000, concurrency=4, timeout=1.0,
                                  max_attempts=max_attempts, transport=httpx.MockTransport(fake),
                                  log=logs.append, backoff_scale=0.001, **kw))
    return s, logs


def rows_of(db):
    c = dbmod.connect(db)
    try:
        return [tuple(r) for r in c.execute("SELECT * FROM serp_rows ORDER BY store_id, keyword, day, position")]
    finally:
        c.close()


def test_crawl_end_to_end_with_failures(tmp_path):
    db = str(tmp_path / "c.db")
    r429 = httpx.Response(429, json={"error": "rate_limited"}, headers={"Retry-After": "0.01"})
    soft = httpx.Response(200, json={"store_id": "S1", "keyword": "oats", "day": "d1", "page": 1,
                                     "has_next": False, "results": []})
    script = {
        ("S1", "oats", "d1", 1): [r429, httpx.Response(500, json={}), soft],   # 1 uncounted + 2 counted
        ("S1", "oats", "d1", 2): [httpx.ConnectError("refused")],             # uncounted
        ("S2", "oats", "d1", 3): [httpx.Response(502, json={})] * 10,          # gives up
        ("S2", "oats", "d1", 2): [httpx.Response(404, json={})],               # 4xx: give up at once
        ("S1", "matcha", "d1", 1): [httpx.ReadTimeout("slow")],
    }
    fake = Fake(script, fail_lists=1)
    s, logs = run(db, fake)
    assert s["status"] == "finished"
    assert any(l.startswith("fresh crawl: 4 page-1 tasks") for l in logs)
    c = dbmod.connect(db)
    t = {tuple(r[:4]): (r[4], r[5], r[6]) for r in c.execute(
        "SELECT store_id, keyword, day, page, status, attempts, last_error FROM tasks")}
    assert t[("S1", "oats", "d1", 1)] == ("done", 2, None)
    assert t[("S1", "oats", "d1", 2)][:2] == ("done", 0)
    assert t[("S2", "oats", "d1", 3)] == ("gave_up", 4, "http_502")
    assert t[("S2", "oats", "d1", 2)] == ("gave_up", 1, "http_404")
    assert t[("S1", "matcha", "d1", 1)] == ("done", 1, None)
    assert t[("S2", "matcha", "d1", 1)][0] == "done"     # legit total 0 accepted
    assert len(t) == 2 * 3 + 2                            # pages 2..3 enqueued for oats only
    assert fake.calls[("S2", "oats", "d1", 3)] == 4      # exactly max_attempts requests
    # every attempt logged, exactly one accepted raw row per done task
    raw = c.execute("SELECT error, COUNT(*) FROM raw_pages GROUP BY error").fetchall()
    raw = {r[0]: r[1] for r in raw}
    assert raw["http_429"] == 1 and raw["conn_error"] == 1 and raw["http_500"] == 1
    assert raw["soft_empty_no_total"] == 1 and raw["timeout"] == 1 and raw["http_502"] == 4
    acc = c.execute("SELECT store_id, keyword, day, page, COUNT(*) FROM raw_pages WHERE accepted=1 "
                    "GROUP BY 1,2,3,4").fetchall()
    assert all(r[4] == 1 for r in acc) and len(acc) == sum(1 for v in t.values() if v[0] == "done")
    # rows match truth for done pages
    for (st, kw, d, pg), (status, *_rest) in t.items():
        if status != "done":
            continue
        got = [tuple(r) for r in c.execute(
            "SELECT position, product_id, price, in_stock, sponsored FROM serp_rows "
            "WHERE store_id=? AND keyword=? AND day=? AND page=? ORDER BY position", (st, kw, d, pg))]
        exp = [(r["position"], r["product_id"], float(r["price"]), int(r["in_stock"]), int(r["sponsored"]))
               for r in truth(st, kw, d)[(pg - 1) * 8: pg * 8]]
        assert got == exp
    p = c.execute("SELECT total, n_results, echo_store_id, raw_page_id FROM pages "
                  "WHERE store_id='S1' AND keyword='oats' AND page=1").fetchone()
    assert (p[0], p[1], p[2]) == (20, 8, "S1")
    assert c.execute("SELECT accepted FROM raw_pages WHERE id=?", (p[3],)).fetchone()[0] == 1
    assert c.execute("SELECT status FROM runs").fetchone()[0] == "finished"
    assert c.execute("SELECT COUNT(*) FROM stores").fetchone()[0] == 2
    assert [r[0] for r in c.execute("SELECT day FROM crawl_days")] == ["d1"]
    c.close()
    assert s["rate_limited_429"] == 2 and s["conn_errors"] == 1 and s["gave_up_total"] == 2


def test_rerun_after_completion_makes_no_search_requests(tmp_path):
    db = str(tmp_path / "c.db")
    run(db, Fake())
    before = rows_of(db)
    fake = Fake()
    s, logs = run(db, fake)
    assert sum(v for k, v in fake.calls.items() if isinstance(k, tuple)) == 0
    assert fake.calls["/v1/stores"] == 1 and fake.calls["/v1/keywords"] == 1
    assert s["requests"] == 2 and s["status"] == "finished"
    assert any(l.startswith("resuming: 8/8 pages done") for l in logs)
    assert rows_of(db) == before


def test_resume_after_crash_only_fetches_remaining(tmp_path):
    db = str(tmp_path / "c.db")
    run(db, Fake())
    clean = rows_of(db)
    # simulate a SIGKILL mid-crawl: some tasks left in_flight / pending, their pages never written
    c = dbmod.connect(db)
    c.execute("UPDATE tasks SET status='in_flight' WHERE store_id='S1' AND keyword='oats' AND page=3")
    c.execute("UPDATE tasks SET status='pending' WHERE store_id='S2' AND keyword='oats' AND page=2")
    c.execute("DELETE FROM serp_rows WHERE keyword='oats' AND ((store_id='S1' AND page=3) OR (store_id='S2' AND page=2))")
    c.execute("DELETE FROM pages WHERE keyword='oats' AND ((store_id='S1' AND page=3) OR (store_id='S2' AND page=2))")
    c.execute("INSERT INTO runs(started_at, base_url, status) VALUES ('x','u','running')")
    c.commit(); c.close()
    fake = Fake()
    s, logs = run(db, fake)
    searched = {k for k in fake.calls if isinstance(k, tuple)}
    assert searched == {("S1", "oats", "d1", 3), ("S2", "oats", "d1", 2)}
    assert any("resuming: 6/8 pages done" in l and "1 in_flight reset" in l for l in logs)
    assert rows_of(db) == clean
    c = dbmod.connect(db)
    assert c.execute("SELECT COUNT(*) FROM runs WHERE status='running'").fetchone()[0] == 0
    c.close()


def test_gate_global_pause_blocks_all_and_rate_limits():
    async def go():
        clock = [0.0]
        slept = []

        async def fake_sleep(d):
            slept.append(d)
            clock[0] += d

        g = C.Gate(10.0, clock=lambda: clock[0], sleep=fake_sleep)
        times = []
        for _ in range(3):
            await g.acquire()
            times.append(clock[0])
        assert times == pytest.approx([0.0, 0.1, 0.2])
        g.pause(2.0)
        await g.acquire()
        assert clock[0] == pytest.approx(2.2)
    asyncio.run(go())


# ----------------------------------------------------------------------------- outage budget
def test_outage_budget_stops_cleanly(tmp_path):
    db = str(tmp_path / "o.db")

    def down(req):
        raise httpx.ConnectError("connection refused")

    logs = []
    s = asyncio.run(C.crawl_async(db, "http://fake", ["d1"], rps=1000, concurrency=2, timeout=1.0,
                                  transport=httpx.MockTransport(down), log=logs.append,
                                  backoff_scale=0.001, max_outage=0.05))
    assert s["status"] == "interrupted" and s["stop_reason"] == "server_unreachable"
    assert s["conn_errors"] >= 2
    assert any("server unreachable for 0.05s; progress saved, re-run to resume" in l for l in logs)
    c = dbmod.connect(db)
    assert [tuple(r) for r in c.execute("SELECT status, finished_at IS NOT NULL FROM runs")] == [("interrupted", 1)]
    c.close()


def test_outage_resets_on_any_response(tmp_path):
    """Intermittent refusals never add up to an outage as long as responses come through in between."""
    db = str(tmp_path / "o.db")
    n = Counter()
    inner = Fake()

    def flaky(req):
        n["i"] += 1
        if n["i"] % 2 == 0:
            raise httpx.ConnectError("reset")
        return inner(req)

    s, _ = run(db, flaky, max_outage=0.0)     # 0s budget: only a 2nd CONSECUTIVE failure could trip it
    assert s["status"] == "finished" and "stop_reason" not in s and s["conn_errors"] > 0


def test_cli_exits_2_when_server_unreachable(tmp_path, monkeypatch, capsys):
    import socket
    with socket.socket() as sk:                 # a port nobody listens on
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    monkeypatch.setenv("NETR_MAX_OUTAGE", "1")
    rc = C.main(["--base-url", f"http://127.0.0.1:{port}", "--db", str(tmp_path / "cli.db"), "--days", "2026-11-01"])
    out = capsys.readouterr().out
    assert rc == C.EXIT_UNREACHABLE == 2
    assert "server unreachable for 1s; progress saved, re-run to resume" in out


def test_outage_mid_crawl_stops_and_resume_finishes(tmp_path):
    db = str(tmp_path / "o.db")
    inner = Fake()
    n = Counter()

    def dies(req):                     # lists + first 2 searches succeed, then the server goes away
        if req.url.path == "/v1/search":
            n["s"] += 1
            if n["s"] > 2:
                raise httpx.ConnectError("connection refused")
        return inner(req)

    s, logs = run(db, dies, max_outage=0.05)
    assert s["status"] == "interrupted" and s["stop_reason"] == "server_unreachable"
    c = dbmod.connect(db)
    assert c.execute("SELECT COUNT(*) FROM tasks WHERE status='in_flight'").fetchone()[0] == 0
    assert c.execute("SELECT COUNT(*) FROM tasks WHERE status='done'").fetchone()[0] >= 1
    c.close()
    s2, logs2 = run(db, Fake())        # server back: resume completes, same rows as a clean crawl
    assert s2["status"] == "finished" and any(l.startswith("resuming:") for l in logs2)
    clean = str(tmp_path / "clean.db")
    run(clean, Fake())
    assert rows_of(db) == rows_of(clean)
