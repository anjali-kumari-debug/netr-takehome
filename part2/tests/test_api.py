"""API tests (CONTRACT §5). Independent of the metrics/agent implementations: those are
monkeypatched so the tests survive the stubs being replaced."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from netr import api, metrics
from netr.db import connect, init_db

PART2 = Path(__file__).resolve().parents[1]
SAMPLE = PART2 / "tests" / "fixtures" / "brief_sample.json"

ASK_KEYS = {"answer", "verified", "unverified_numbers", "latest_day", "tool_calls", "provider", "model", "error"}


@pytest.fixture
def empty_db(tmp_path):
    p = tmp_path / "t.db"
    conn = connect(str(p))
    init_db(conn)
    conn.close()
    return str(p)


@pytest.fixture
def dist(tmp_path):
    d = tmp_path / "dist"
    d.mkdir()
    (d / "index.html").write_text("<!doctype html><title>brief</title><div id=root></div>")
    return str(d)


def client(**kw) -> TestClient:
    return TestClient(api.create_app(**kw))


def test_demo_brief_served(empty_db, dist):
    c = client(db_path=empty_db, demo_brief=str(SAMPLE), web_dist=dist)
    r = c.get("/api/brief")
    assert r.status_code == 200
    assert r.json() == {**json.loads(SAMPLE.read_text()), "demo": True}
    r = c.get("/api/brief", params={"city": "Pune"})
    assert r.json()["city"] == "Pune"
    cov = c.get("/api/coverage").json()
    assert cov == json.loads(SAMPLE.read_text())["coverage"]


def test_demo_brief_from_env(monkeypatch, empty_db, dist):
    monkeypatch.setenv("NETR_DEMO_BRIEF", str(SAMPLE))
    monkeypatch.setenv("NETR_DB", empty_db)
    monkeypatch.setenv("NETR_WEB_DIST", dist)
    r = TestClient(api.create_app()).get("/api/brief")
    assert r.status_code == 200 and r.json()["brand"] == "Peakfuel"


def test_metrics_not_implemented_is_503(monkeypatch, empty_db, dist):
    def boom(*a, **k):
        raise NotImplementedError
    monkeypatch.setattr(metrics, "brief", boom)
    monkeypatch.delenv("NETR_DEMO_BRIEF", raising=False)
    r = client(db_path=empty_db, web_dist=dist, demo_brief="").get("/api/brief")
    assert r.status_code == 503
    body = r.json()
    assert body["error"] == "data_not_ready" and "not implemented" in body["detail"]


def test_coverage_not_implemented_is_503(monkeypatch, empty_db, dist):
    from netr import checks

    def boom(*a, **k):
        raise NotImplementedError
    monkeypatch.setattr(checks, "coverage_report", boom)
    r = client(db_path=empty_db, web_dist=dist, demo_brief="").get("/api/coverage")
    assert r.status_code == 503 and r.json()["error"] == "data_not_ready"


def test_missing_db_is_503(tmp_path, dist):
    r = client(db_path=str(tmp_path / "nope.db"), web_dist=dist, demo_brief="").get("/api/brief")
    assert r.status_code == 503 and "not found" in r.json()["detail"]


def test_brief_cached_until_db_changes(monkeypatch, empty_db, dist):
    calls = []
    monkeypatch.setattr(metrics, "brief", lambda conn, brand=None, city=None: calls.append(city) or {"city": city})
    c = client(db_path=empty_db, web_dist=dist, demo_brief="")
    assert c.get("/api/brief").json() == {"city": None}
    c.get("/api/brief")
    c.get("/api/brief", params={"city": "Pune"})
    assert calls == [None, "Pune"]
    import os
    st = os.stat(empty_db)
    os.utime(empty_db, ns=(st.st_atime_ns, st.st_mtime_ns + 10**9))
    c.get("/api/brief")
    assert calls == [None, "Pune", None]


def test_ask_agent_missing_returns_contract_shape(monkeypatch, empty_db, dist):
    monkeypatch.setitem(sys.modules, "netr.ask.agent", None)  # forces ImportError
    r = client(db_path=empty_db, demo_brief=str(SAMPLE), web_dist=dist).post(
        "/api/ask", json={"question": "How did we do on protein bar this week?"})
    assert r.status_code == 200
    body = r.json()
    assert ASK_KEYS <= body.keys()
    assert body["error"] and body["answer"] and body["verified"] is False
    assert body["tool_calls"] == [] and body["latest_day"] == "2026-11-14"


def test_ask_agent_raises_returns_error(monkeypatch, empty_db, dist):
    import types
    mod = types.ModuleType("netr.ask.agent")

    def answer(q, h, conn):
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    mod.answer = answer
    monkeypatch.setitem(sys.modules, "netr.ask.agent", mod)
    body = client(db_path=empty_db, web_dist=dist, demo_brief="").post(
        "/api/ask", json={"question": "hi", "history": [{"role": "user", "content": "x"}]}).json()
    assert ASK_KEYS <= body.keys() and "ANTHROPIC_API_KEY" in body["error"]


def test_ask_passes_history_and_merges(monkeypatch, empty_db, dist):
    import types
    seen = {}
    mod = types.ModuleType("netr.ask.agent")

    def answer(q, h, conn):
        seen["q"], seen["h"] = q, h
        return {"answer": "**41%**", "verified": True, "tool_calls": [{"name": "get_trend", "args": {}, "result": {}}],
                "model": "m", "error": None}
    mod.answer = answer
    monkeypatch.setitem(sys.modules, "netr.ask.agent", mod)
    hist = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}]
    body = client(db_path=empty_db, web_dist=dist, demo_brief="").post(
        "/api/ask", json={"question": "q", "history": hist}).json()
    assert seen == {"q": "q", "h": hist}
    assert ASK_KEYS <= body.keys() and body["verified"] is True and body["error"] is None


def test_series_rejects_bad_metric(empty_db, dist):
    r = client(db_path=empty_db, web_dist=dist, demo_brief="").get("/api/series", params={"metric": "x"})
    assert r.status_code == 400


def test_serp_shape(empty_db, dist):
    body = client(db_path=empty_db, web_dist=dist, demo_brief="").get(
        "/api/serp", params={"store_id": "S01", "keyword": "protein bar", "day": "2026-11-14"}).json()
    assert body == {"cell": None, "rows": []}


def test_static_index_served_and_api_not_shadowed(empty_db, dist):
    c = client(db_path=empty_db, demo_brief=str(SAMPLE), web_dist=dist)
    r = c.get("/")
    assert r.status_code == 200 and "<div id=root>" in r.text
    assert c.get("/api/health").json()["ok"] is True


def test_built_page_exists():
    assert (PART2 / "web" / "dist" / "index.html").exists(), "run `npm run build` in part2/web"
