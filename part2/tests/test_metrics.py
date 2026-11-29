"""metrics.py vs the independent oracle (evals/oracle.py, evals/expected_findings.json)."""
from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path

import pytest

PART2 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PART2))
sys.path.insert(0, str(PART2 / "evals"))

import oracle  # noqa: E402
from netr import metrics as M  # noqa: E402
from netr.checks import run_checks  # noqa: E402
from netr.db import BRAND, connect  # noqa: E402

TOL = 1e-9
EXPECTED = json.loads((PART2 / "evals" / "expected_findings.json").read_text())
KEYWORDS = ["protein bar", "energy bar", "oats", "matcha powder", "peanut butter"]


def _builder():
    spec = importlib.util.spec_from_file_location("make_fixture_db", PART2 / "tests" / "fixtures" / "make_fixture_db.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _build(tmp_path_factory, variant):
    path = str(tmp_path_factory.mktemp(variant) / f"{variant}.db")
    _builder().build(path, variant)
    conn = connect(path)
    run_checks(conn)
    return conn


@pytest.fixture(scope="module")
def conn(tmp_path_factory):
    c = _build(tmp_path_factory, "default")
    yield c
    c.close()


@pytest.fixture(scope="module")
def moved(tmp_path_factory):
    c = _build(tmp_path_factory, "moved")
    yield c
    c.close()


def _close(a, b, tol=TOL):
    if a is None or b is None:
        return a is None and b is None
    return abs(a - b) <= tol


def _cities():
    return oracle.cities()


# ----------------------------------------------------------------------------- shares
@pytest.mark.parametrize("metric", ["organic", "sponsored"])
def test_share_overall_and_by_city(conn, metric):
    v, cov = oracle.share(metric, BRAND)
    got = M.share(conn, metric)
    assert _close(got["value"], v) and _close(got["coverage"], cov)
    for c in _cities():
        v, cov = oracle.share(metric, BRAND, city=c)
        got = M.share(conn, metric, city=c)
        assert _close(got["value"], v) and _close(got["coverage"], cov), c


@pytest.mark.parametrize("metric", ["organic", "sponsored"])
def test_share_keyword_city_and_day_range(conn, metric):
    days = oracle.days()
    for kw in KEYWORDS:
        for c in _cities():
            v, cov = oracle.share(metric, BRAND, keyword=kw, city=c)
            got = M.share(conn, metric, keyword=kw, city=c)
            assert _close(got["value"], v) and _close(got["coverage"], cov), (kw, c)
            v, _ = oracle.share(metric, BRAND, day_from=days[3], day_to=days[6], keyword=kw, city=c)
            got = M.share(conn, metric, day_from=days[3], day_to=days[6], keyword=kw, city=c)
            assert _close(got["value"], v), (kw, c, "range")
            assert got["day_from"] == days[3] and got["day_to"] == days[6]


def test_share_other_brand_and_store(conn):
    store = sorted(oracle.effective_stores())[0]
    for b in ("Brawn", "Nutrova"):
        for metric in ("organic", "sponsored"):
            v, cov = oracle.share(metric, b, store_id=store)
            got = M.share(conn, metric, brand=b, store_id=store)
            assert _close(got["value"], v) and _close(got["coverage"], cov)


@pytest.mark.parametrize("metric", ["organic", "sponsored"])
def test_trend_and_series_vs_oracle(conn, metric):
    filters = [{}] + [{"city": c} for c in _cities()] + [{"keyword": kw, "city": c} for kw in KEYWORDS for c in _cities()]
    for f in filters:
        exp = oracle.trend(metric, BRAND, **f)
        got = M.trend(conn, metric, **f)
        assert got["latest_day"] == exp["latest_day"]
        for k in ("latest", "prior7", "delta_pp"):
            assert _close(got[k], exp[k]), (f, k, got[k], exp[k])
        ser = M.daily_series(conn, metric, **f)
        assert [p["day"] for p in ser] == oracle.days()
        for p, (d, v) in zip(ser, oracle.daily(metric, BRAND, **f)):
            assert _close(p["value"], v), (f, d)


def test_null_not_zero(conn):
    pune = next(c for c in _cities() if all(not oracle.rows(s, "matcha powder", oracle.days()[0])
                                             for s, v in oracle.effective_stores().items() if v["city"] == c))
    got = M.share(conn, "organic", keyword="matcha powder", city=pune)
    assert got["value"] is None and got["n_cells"] == 0
    assert got["coverage"] == 1.0  # measured, just no results
    t = M.trend(conn, "organic", keyword="matcha powder", city=pune)
    assert t["latest"] is None and t["prior7"] is None and t["delta_pp"] is None
    assert all(p["value"] is None for p in M.daily_series(conn, "organic", keyword="matcha powder", city=pune))
    nothing = M.share(conn, "organic", city="Atlantis")
    assert nothing["value"] is None and nothing["coverage"] == 0.0


def test_weights_are_volume_based(conn, tmp_path):
    # make one keyword dwarf the rest: the overall share must converge to that keyword's share
    copy = connect(str(tmp_path / "w.db"))
    conn.backup(copy)
    copy.execute("UPDATE keywords SET monthly_searches = 1000000000000 WHERE keyword = 'oats'")
    copy.commit()
    assert abs(M.share(copy, "organic")["value"] - M.share(copy, "organic", keyword="oats")["value"]) < 1e-6
    assert not _close(M.share(conn, "organic")["value"], M.share(conn, "organic", keyword="oats")["value"], 1e-3)
    copy.close()


# ----------------------------------------------------------------------------- change point
def test_change_point_unit():
    s = [{"day": f"d{i:02d}", "value": v} for i, v in enumerate([0.5, 0.5, 0.5, 0.5, 0.2, 0.2, 0.2])]
    assert M.change_point(s) == "d04"
    assert M.change_point(s, threshold=0.31) is None
    assert M.change_point(s[:6]) is None  # only 2 values after
    with_none = s[:4] + [{"day": "dx", "value": None}] + s[4:]
    assert M.change_point(with_none) == "d04"
    assert M.change_point([{"day": "a", "value": None}] * 8) is None


# ----------------------------------------------------------------------------- findings
def _key(x, fields):
    return tuple(x[f] for f in fields)


def test_competitor_shifts_equal_expected(conn):
    got = M.competitor_shifts(conn)
    exp = EXPECTED["competitor_shifts"]
    f = ("brand", "keyword", "city", "metric", "since")
    assert sorted(_key(x, f) for x in got) == sorted(_key(x, f) for x in exp)
    by = {_key(x, f): x for x in got}
    for e in exp:
        g = by[_key(e, f)]
        for k in ("baseline", "now", "delta_pp"):
            assert abs(g[k] - e[k]) <= 1e-6
    # city filter
    for c in _cities():
        assert sorted(_key(x, f) for x in M.competitor_shifts(conn, city=c)) == \
            sorted(_key(x, f) for x in exp if x["city"] == c)


def test_losses_equal_expected(conn):
    got = M.losses(conn)
    exp = EXPECTED["losses"]
    assert [(x["keyword"], x["city"], x["since"]) for x in got] == [(x["keyword"], x["city"], x["since"]) for x in exp]
    for g, e in zip(got, exp):
        for k in ("delta_pp", "impact", "baseline", "now"):
            assert abs(g[k] - e[k]) <= 1e-6
        assert g["monthly_searches"] == oracle.keywords()[g["keyword"]]
        assert g["store_id"] is None and g["store_name"] is None
        # store drill-down: every effective store in the city, same `since`
        city_stores = sorted(s for s, v in oracle.effective_stores().items() if v["city"] == g["city"])
        assert [s["store_id"] for s in g["stores"]] == city_stores
        for s in g["stores"]:
            ser = oracle.daily("organic", BRAND, keyword=g["keyword"], store_id=s["store_id"])
            before = [v for d, v in ser if d < g["since"] and v is not None]
            after = [v for d, v in ser if d >= g["since"] and v is not None]
            assert _close(s["baseline"], sum(before) / len(before))
            assert _close(s["now"], sum(after) / len(after))
        t = oracle.trend("organic", BRAND, keyword=g["keyword"], city=g["city"])
        assert _close(g["latest"], t["latest"]) and _close(g["prior7"], t["prior7"])


def test_loss_causes(conn):
    got = {x["keyword"]: x for x in M.losses(conn)}
    pb = got["protein bar"]
    types = [c["type"] for c in pb["causes"]]
    assert "competitor" in types and "stock" in types
    comp = next(c for c in pb["causes"] if c["type"] == "competitor")
    assert comp["brand"] == "Brawn" and comp["since"] == "2026-11-11"
    assert "both ad slots" in comp["text"] and "20% → 100%" in comp["text"]
    stock = next(c for c in pb["causes"] if c["type"] == "stock")
    assert {a["product_id"] for a in EXPECTED["stock_alerts"]} == {stock["product_id"]}
    assert "Whitefield" in stock["text"] and "Jayanagar" in stock["text"]
    # ads cause fires iff our sponsored share latest < prior7 by >= 10pp (rule, recomputed from the oracle)
    for L in got.values():
        t = oracle.trend("sponsored", BRAND, keyword=L["keyword"], city=L["city"])
        fires = t["delta_pp"] is not None and t["delta_pp"] <= -10
        assert fires == any(c["type"] == "ads" for c in L["causes"])
    # energy bar: Brawn shifted on both metrics -> one competitor cause naming both
    eb = [c for c in got["energy bar"]["causes"] if c["type"] == "competitor"]
    assert len(eb) == 1 and "organic" in eb[0]["text"] and "ad slots" in eb[0]["text"]


def test_stock_alerts_equal_expected(conn):
    f = ("product_id", "store_id", "oos_since", "days_oos")
    got = M.stock_alerts(conn)
    assert sorted(_key(x, f) for x in got) == sorted(_key(x, f) for x in EXPECTED["stock_alerts"])
    exp_rate = {(x["product_id"], x["store_id"]): x["prior_in_stock_rate"] for x in EXPECTED["stock_alerts"]}
    for a in got:
        assert _close(a["prior_in_stock_rate"], exp_rate[(a["product_id"], a["store_id"])])
        assert a["keywords"] and a["store_name"] == oracle.stores()[a["store_id"]]["name"]


def test_stock_status_matches_oracle_consensus(conn):
    a = EXPECTED["stock_alerts"][0]
    got = M.stock_status(conn, store_id=a["store_id"])
    rows = {(r["product_id"], r["day"]): r["status"] for r in got}
    for d in oracle.days():
        assert rows[(a["product_id"], d)] == oracle.stock_consensus(a["product_id"], a["store_id"], d)
    one_day = M.stock_status(conn, store_id=a["store_id"], day=oracle.days()[-1])
    assert one_day and {r["day"] for r in one_day} == {oracle.days()[-1]}
    assert {r["status"] for r in got} <= {"oos", "in_stock", "unknown"}


def test_latest_day_derived(conn, tmp_path):
    assert M.latest_day(conn) == EXPECTED["latest_day"]
    copy = connect(str(tmp_path / "copy.db"))
    conn.backup(copy)
    last = M.latest_day(copy)
    copy.execute("DELETE FROM cell_status WHERE day = ?", (last,))
    copy.commit()
    new = M.latest_day(copy)
    assert new is not None and new < last
    assert M.trend(copy, "organic")["latest_day"] == new
    assert M.daily_series(copy, "organic")[-1]["day"] == new
    copy.execute("DELETE FROM cell_status")
    copy.commit()
    assert M.latest_day(copy) is None
    assert M.share(copy, "organic")["value"] is None
    copy.close()


# ----------------------------------------------------------------------------- headline / brief
def test_headline_names_loss_competitor_and_stock(conn):
    h = M.headline(conn)
    t = h["text"]
    assert h["severity"] == "bad"
    for s in ("Protein bar", "Bengaluru", "Brawn", "out of stock", "41%", "24%", "Nov 11"):
        assert s in t, s
    assert t.count(".") >= 1 and isinstance(h["facts"], list) and h["facts"]


def test_headline_steady_city(conn):
    quiet = [c for c in _cities() if not any(x["city"] == c for x in EXPECTED["losses"] + EXPECTED["stock_alerts"]
                                             if "city" in x)]
    quiet = [c for c in quiet if not any(oracle.effective_stores()[a["store_id"]]["city"] == c
                                         for a in EXPECTED["stock_alerts"])]
    assert quiet
    h = M.headline(conn, city=quiet[0])
    assert h["severity"] == "good" and h["text"].startswith("Steady")


def test_brief_shape_and_values(conn):
    t0 = time.perf_counter()
    b = M.brief(conn)
    elapsed = time.perf_counter() - t0
    assert elapsed < 1.5, elapsed
    sample = json.loads((PART2 / "tests" / "fixtures" / "brief_sample.json").read_text())
    assert set(b) == set(sample)
    assert b["brand"] == BRAND and b["latest_day"] == EXPECTED["latest_day"] and b["city"] is None
    assert b["cities"] == _cities()
    for m in ("organic", "sponsored"):
        assert set(b["kpis"][m]) == set(sample["kpis"][m])
        exp = oracle.trend(m, BRAND)
        assert _close(b["kpis"][m]["latest"], exp["latest"]) and _close(b["kpis"][m]["prior7"], exp["prior7"])
        assert len(b["kpis"][m]["series"]) == len(oracle.days())
    assert [(x["keyword"], x["city"]) for x in b["losses"]] == [(x["keyword"], x["city"]) for x in EXPECTED["losses"]]
    assert len(b["stock_alerts"]) == len(EXPECTED["stock_alerts"])
    assert len(b["competitors"]) == len(EXPECTED["competitor_shifts"])
    assert b["coverage"]["trusted"] is True
    json.dumps(b)  # serialisable


def test_brief_city_filter(conn):
    for c in _cities():
        b = M.brief(conn, city=c)
        assert b["city"] == c
        assert all(x["city"] == c for x in b["losses"] + b["stock_alerts"] + b["competitors"])
        assert _close(b["kpis"]["organic"]["latest"], oracle.trend("organic", BRAND, city=c)["latest"])


# ----------------------------------------------------------------------------- moved fixture
def test_moved_fixture_excludes_suspect_cells(moved):
    sus = [dict(r) for r in moved.execute(
        "SELECT store_id, keyword, day FROM v_cells WHERE status = 'suspect'")]
    assert sus
    s = sus[0]
    got = M.share(moved, "organic", keyword=s["keyword"], store_id=s["store_id"], day_from=s["day"], day_to=s["day"])
    assert got["value"] is None and got["coverage"] == 0.0 and got["n_cells"] == 0
    # the brief still runs and the findings are unchanged by the excluded cells
    b = M.brief(moved)
    json.dumps(b)
    assert b["latest_day"] == EXPECTED["latest_day"]
    f = ("brand", "keyword", "city", "metric", "since")
    assert sorted(_key(x, f) for x in b["competitors"]) == sorted(_key(x, f) for x in EXPECTED["competitor_shifts"])
    assert [(x["keyword"], x["city"]) for x in b["losses"]] == [(x["keyword"], x["city"]) for x in EXPECTED["losses"]]
    assert b["coverage"]["trusted"] is True and b["coverage"]["cells"]["suspect"] == len(sus)


def test_moved_day_share_ignores_suspect_rows(moved):
    sus = {(r["store_id"], r["keyword"], r["day"]) for r in moved.execute(
        "SELECT store_id, keyword, day FROM v_cells WHERE status = 'suspect'")}
    day = next(iter(sus))[2]
    store = next(iter(sus))[0]
    # every keyword at that store/day is suspect -> no value, not zero
    got = M.share(moved, "organic", store_id=store, day_from=day, day_to=day)
    assert got["value"] is None and got["n_cells"] == 0
    # the city value on that day equals the oracle restricted to the other (clean) stores of the city
    city = oracle.stores()[store]["city"]
    clean = sorted(s for s, v in oracle.effective_stores().items()
                   if v["city"] == city and not any(k[0] == s for k in sus))
    vols = oracle.keywords()
    n_city = sum(1 for v in oracle.effective_stores().values() if v["city"] == city)
    num = den = 0.0
    for s in clean:
        for kw, vol in vols.items():
            x = oracle._cell_share(s, kw, day, BRAND, "organic")
            if x is not None:
                num += vol / n_city * x
                den += vol / n_city
    assert _close(M.share(moved, "organic", city=city, day_from=day, day_to=day)["value"], num / den)
