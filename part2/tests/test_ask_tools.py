import sqlite3

import pytest

from test_ask_helpers import fake_metrics, fixture_db, ro, rw_copy  # noqa: F401  (pytest fixtures)
from netr.ask import tools
from netr.db import connect


def run(conn, name, **a):
    res, err = tools.run_tool(conn, name, a)
    assert not err, res
    return res


def test_schemas_are_strict_and_complete():
    specs = tools.tool_specs()
    names = {s["name"] for s in specs}
    assert {"list_scope", "get_share", "get_trend", "get_series", "get_losses", "get_competitor_shifts", "get_stock",
            "get_stock_alerts", "get_serp", "get_product_rank", "get_prices", "get_coverage", "query_sql"} == names
    for s in specs:
        assert s["input_schema"]["additionalProperties"] is False
        assert set(s["input_schema"]["required"]) <= set(s["input_schema"]["properties"])


def test_list_scope(ro):
    s = run(ro, "list_scope")
    assert s["latest_day"] == s["yesterday"] == "2026-11-14"
    assert s["this_week"] == {"day_from": "2026-11-08", "day_to": "2026-11-14"}
    ids = {x["store_id"] for x in s["stores"]}
    assert "S07" not in ids and "S03" in ids
    assert s["duplicate_stores"][0]["same_as"] == "S03"
    assert s["keywords"][0] == {"keyword": "protein bar", "monthly_searches": 92000}
    assert s["store_counts"]["Bengaluru"] == {"distinct_stores": 6, "store_ids_listed": 7}
    assert s["store_counts"]["Pune"]["distinct_stores"] == 5


def test_bad_args_return_helpful_errors(ro):
    res, err = tools.run_tool(ro, "get_serp", {"store_id": "S99", "keyword": "protein bar"})
    assert err and "S01 (Koramangala" in res["error"]
    res, err = tools.run_tool(ro, "get_serp", {"store_id": "S01", "keyword": "candy"})
    assert err and "protein bar" in res["error"]
    res, err = tools.run_tool(ro, "get_serp", {"store_id": "S01", "keyword": "oats", "day": "2025-01-01"})
    assert err and "2026-11-01" in res["error"]
    res, err = tools.run_tool(ro, "get_share", {"metric": "combined"})
    assert err
    res, err = tools.run_tool(ro, "get_share", {"metric": "organic", "bogus": 1})
    assert err and "unexpected" in res["error"]
    res, err = tools.run_tool(ro, "nope", {})
    assert err


def test_metric_tool_on_stub_is_an_error_not_a_crash(ro, monkeypatch):
    from netr import metrics

    def boom(*a, **k):
        raise NotImplementedError
    monkeypatch.setattr(metrics, "trend", boom)
    res, err = tools.run_tool(ro, "get_trend", {"metric": "organic"})
    assert err and "not available" in res["error"]


def test_serp_depth_gap_nov9(ro):
    r = run(ro, "get_serp", store_id="Koramangala", keyword="protein bar", day="2026-11-09")
    assert r["store_id"] == "S01" and r["cell"]["status"] == "first_screen_only"
    assert max(x["position"] for x in r["rows"]) == 8
    assert any("positions 9-20 were not measured" in n for n in r["notes"])


def test_serp_alias_resolves_to_canonical(ro):
    r = run(ro, "get_serp", store_id="S07", keyword="oats")
    assert r["store_id"] == "S03" and r["store_name"] == "Indiranagar"
    assert any("counted once" in n for n in r["notes"])
    assert r["day"] == "2026-11-14"


def test_product_rank_not_measured_beyond_first_screen(ro):
    r = run(ro, "get_product_rank", keyword="protein bar", brand="Nutrova", store_id="S01", day="2026-11-09")
    s = r["stores"][0]
    assert s["cell_status"] == "first_screen_only" and s["measured_to_position"] == 8
    if s["best_organic_position"] is None:
        assert "not measured" in s["note"]
    # a complete day measures everything
    r2 = run(ro, "get_product_rank", keyword="protein bar", store_id="S01", day="2026-11-08")
    assert r2["stores"][0]["measured_to_position"] == 20


def test_product_rank_empty_matcha_pune(ro):
    r = run(ro, "get_product_rank", keyword="matcha powder", city="Pune", brand="Cocobloom")
    assert r["stores"] and all(s["cell_status"] == "empty" and "no results" in s["note"] for s in r["stores"])


def test_stock_hero_oos(ro):
    r = run(ro, "get_stock", store_id="Whitefield", product_id="P001")
    assert r["day"] == "2026-11-14"
    assert r["rows"] and all(x["status"] == "oos" for x in r["rows"])
    assert r["rows"][0]["store_name"] == "Whitefield"
    hist = run(ro, "get_stock", store_id="S04", product_id="P001", day="all")
    it = hist["items"][0]
    assert it["status_on_latest_day"] == "oos" and it["current_status_since"] == "2026-11-11"
    assert it["runs"][-2]["status"] == "in_stock" and it["runs"][-2]["to"] == "2026-11-10"


def test_stock_history_all_stores_fits_and_parses(ro):
    import json
    from netr.ask.agent import MAX_RESULT_CHARS, _dump
    r = run(ro, "get_stock", product_id="P001", day="all")
    oos = {i["store_id"] for i in r["items"] if i["status_on_latest_day"] == "oos"}
    assert oos == {"S04", "S05"} and r["items"][0]["store_id"] in oos
    s = _dump(r)
    assert len(s) <= MAX_RESULT_CHARS and json.loads(s)["items"]
    broad = run(ro, "get_stock", day="all")
    s = _dump(broad)
    assert len(s) <= MAX_RESULT_CHARS
    parsed = json.loads(s)
    assert parsed["items"][0]["status_on_latest_day"] == "oos"


def test_dump_trims_structurally():
    import json
    from netr.ask.agent import MAX_RESULT_CHARS, _dump
    big = {"latest_day": "2026-11-14", "rows": [{"x": "y" * 100}] * 2000, "notes": ["n"]}
    s = _dump(big)
    d = json.loads(s)
    assert len(s) <= MAX_RESULT_CHARS and d["truncated"] is True and 0 < len(d["rows"]) < 2000


def test_stock_default_brand_and_cap(ro):
    r = run(ro, "get_stock")
    assert r["brand"] == "Peakfuel" and all(x["brand"] == "Peakfuel" for x in r["rows"])
    assert len(r["rows"]) <= tools.MAX_ROWS
    assert r["rows"][0]["status"] == "oos"  # oos listed first


def test_prices(ro):
    r = run(ro, "get_prices", brand="Peakfuel", keyword="protein bar", city="Bengaluru", day="2026-11-12")
    row = r["rows"][0]
    assert row["lowest_price"] <= row["avg_price"] <= row["highest_price"]
    assert 0 <= row["avg_discount_pct"] <= 15
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from evals import oracle
    assert row["lowest_price"] == oracle.lowest_price("Peakfuel", "protein bar", "Bengaluru", "2026-11-12")


def test_coverage_lists_nov9_gap(ro):
    r = run(ro, "get_coverage")
    gaps = [g for g in r["non_complete_cells"] if g["status"] == "first_screen_only"]
    assert {g["day"] for g in gaps} == {"2026-11-09"}
    assert "S07" not in sum((g["store_ids"] for g in r["non_complete_cells"]), [])


def test_share_wrapper_adds_pct_names_and_null_note(ro, fake_metrics):
    r = run(ro, "get_share", metric="organic", keyword="protein bar", store_id="S04")
    assert r["value_pct"] == 41.0 and r["store_name"] == "Whitefield" and r["latest_day"] == "2026-11-14"
    assert r["day_from"] == r["day_to"] == "2026-11-14"
    m = run(ro, "get_share", metric="organic", keyword="matcha powder", city="Pune")
    assert m["value"] is None and m["value_pct"] is None
    assert "no results" in m["note"] and "NOT a 0%" in m["note"]
    g = run(ro, "get_share", metric="organic", keyword="oats", by="city")
    assert [x["city"] for x in g["groups"]] == ["Bengaluru", "Pune"]


def test_trend_losses_shifts_alerts_wrappers(ro, fake_metrics):
    t = run(ro, "get_trend", metric="organic", keyword="protein bar", city="Bengaluru")
    assert t["latest_pct"] == 24.3 and t["delta_pp"] == -11.3
    l = run(ro, "get_losses")["losses"][0]
    assert l["delta_pp"] == -16.5 and l["impact"] == -15206 and l["now_pct"] == 24.3 and l["baseline_pct"] == 40.8
    assert l["stores"][0]["delta_pp"] == -25.0
    c = run(ro, "get_competitor_shifts", city="Bengaluru")["shifts"][0]
    assert c["now_pct"] == 100.0 and c["delta_pp"] == 80.0
    a = run(ro, "get_stock_alerts")["alerts"][0]
    assert a["prior_in_stock_rate_pct"] == 100.0
    s = run(ro, "get_series", metric="organic")
    assert s["series"][-1]["value"] is None and s["series"][-1]["note"]
    assert ("trend", {"brand": "Peakfuel", "keyword": "protein bar", "city": "Bengaluru", "store_id": None}) in fake_metrics


# ------------------------------------------------------------ query_sql hardening

def test_query_sql_select_ok(fixture_db):
    conn = connect(fixture_db, readonly=True)
    r = run(conn, "query_sql", sql="SELECT store_id, COUNT(*) FROM v_rows WHERE day='2026-11-14' GROUP BY store_id")
    assert r["columns"][0] == "store_id" and "S07" not in [x[0] for x in r["rows"]]
    r = run(conn, "query_sql", sql="WITH x AS (SELECT keyword FROM keywords) SELECT COUNT(*) FROM x")
    assert r["rows"] == [[12]]
    r = run(conn, "query_sql", sql="SELECT * FROM serp_rows")
    assert len(r["rows"]) == 200 and r["truncated"] is True


@pytest.mark.parametrize("sql", [
    "INSERT INTO stores VALUES ('S99','x','y',0,0,'t')",
    "DELETE FROM serp_rows",
    "UPDATE stores SET name='x'",
    "DROP TABLE stores",
    "ATTACH DATABASE '/tmp/x.db' AS x",
    "PRAGMA journal_mode=DELETE",
    "PRAGMA user_version=5",
    "SELECT * FROM raw_pages",
    "SELECT body FROM raw_pages LIMIT 1",
    "SELECT * FROM pages",
    "SELECT * FROM tasks",
    "SELECT * FROM meta",
    "SELECT * FROM sqlite_master",
    "WITH x AS (SELECT * FROM raw_pages) SELECT * FROM x",
    "WITH raw_pages AS (SELECT * FROM raw_pages) SELECT COUNT(*) FROM raw_pages",
    "SELECT COUNT(*) FROM raw_pages",
    "SELECT COUNT(*) FROM sqlite_master",
    "SELECT * FROM stores WHERE store_id IN (SELECT store_id FROM raw_pages)",
    "SELECT load_extension('x')",
    "SELECT 1; DELETE FROM stores",
    "/* hi */ DELETE FROM stores",
    "CREATE TEMP TABLE t(x)",
])
def test_query_sql_refuses(fixture_db, sql):
    conn = connect(fixture_db, readonly=True)
    res, err = tools.run_tool(conn, "query_sql", {"sql": sql})
    assert err, (sql, res)
    # nothing changed
    c = sqlite3.connect(fixture_db)
    assert c.execute("SELECT COUNT(*) FROM stores").fetchone()[0] == 12
    assert c.execute("PRAGMA user_version").fetchone()[0] == 0


def test_query_sql_refuses_even_on_writable_conn(rw_copy):
    conn = connect(rw_copy)  # read-write connection handed in by mistake
    for sql in ("INSERT INTO stores VALUES ('S99','x','y',0,0,'t')", "SELECT * FROM raw_pages"):
        res, err = tools.run_tool(conn, "query_sql", {"sql": sql})
        assert err
    assert conn.execute("SELECT COUNT(*) FROM stores").fetchone()[0] == 12
    conn.execute("SELECT * FROM raw_pages LIMIT 1")  # authorizer did not leak onto the caller's conn


def test_query_sql_timeout(fixture_db, monkeypatch):
    monkeypatch.setattr(tools, "SQL_TIMEOUT_S", 0.2)
    conn = connect(fixture_db, readonly=True)
    res, err = tools.run_tool(conn, "query_sql", {"sql":
        "WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n) SELECT COUNT(*) FROM n"})
    assert err and "stopped" in res["error"]
