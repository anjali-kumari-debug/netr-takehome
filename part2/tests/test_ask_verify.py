import pytest

from test_ask_helpers import fixture_db, ro  # noqa: F401
from netr.ask import tools
from netr.ask.tools import add_pct
from netr.ask.verify import extract_numbers, verify

TREND = add_pct({"metric": "organic", "keyword": "protein bar", "city": "Bengaluru", "latest_day": "2026-11-14",
                 "latest": 0.24305555555555558, "prior7": 0.3561, "delta_pp": -11.3, "coverage_latest": 1.0})
LOSS = add_pct({"losses": [{"keyword": "protein bar", "city": "Bengaluru", "baseline": 0.4083333333333333,
                            "now": 0.24305555555555558, "since": "2026-11-11", "delta_pp": -16.527777777777775,
                            "monthly_searches": 92000, "impact": -15205.555555555553,
                            "causes": [{"type": "ads", "text": "Our sponsored share fell 40pp → 0%"}]}]})
SHIFT = add_pct({"shifts": [{"brand": "Brawn", "metric": "sponsored", "baseline": 0.2, "now": 1.0,
                             "delta_pp": 80.0, "since": "2026-11-11"}]})


def u(text, *results, **kw):
    return verify(text, list(results), **kw)["unverified_numbers"]


def test_extract_ignores_dates_ids_positions_counts():
    t = ("Since Nov 11 (2026-11-11, 11/11) our P001 at S04 was #1, position 3 and 3rd; positions 9-20 "
         "were not measured; out of stock for 4 days at 2 stores; rank 12; top 8; 11th November.")
    assert extract_numbers(t) == []


def test_extract_units():
    ns = extract_numbers("fell 16.5pp from 41% to 24%, about 92,000 searches (15.2k) at ₹85, 41–24%")
    got = [(n["value"], n["unit"]) for n in ns]
    assert got == [(16.5, "pct"), (41, "pct"), (24, "pct"), (92000, "plain"), (15200, "plain"), (85, "plain"),
                   (41, "pct"), (24, "pct")]
    assert [(n["value"], n["unit"]) for n in extract_numbers("from 41 to 24%")] == [(41, "pct"), (24, "pct")]


def test_correct_answers_pass():
    good = [
        "Protein bar in Bengaluru: organic share is 24% on Nov 14, down 11.3pp vs the prior 7 days (36%).",
        "Organic share fell from 41% to 24.3% since Nov 11 (−16.5 pp), worth about 15,206 monthly searches of 92,000.",
        "Brawn took both ad slots: sponsored share went from 20% to 100% (+80pp) since 2026-11-11.",
        "Our sponsored share fell 40pp to 0%.",
        "Down 17 points from 41% to 24%.",  # 41-24 = within-object gap of baseline vs now (16.5 -> 17)
    ]
    for g in good:
        assert u(g, TREND, LOSS, SHIFT) == [], g


@pytest.mark.parametrize("bad,expect", [
    ("Organic share is 31% on the latest day.", ["31%"]),
    ("Organic share fell 12pp.", ["12pp"]),
    ("It dropped from 41% to 22%.", ["22%"]),
    ("That costs about 20,000 searches a month.", ["20,000"]),
    ("Brawn now holds 90% of ad slots.", ["90%"]),
])
def test_injected_wrong_numbers_flagged(bad, expect):
    assert u(bad, TREND, LOSS, SHIFT) == expect


def test_pp_does_not_match_positions_or_prices(ro):
    serp, err = tools.run_tool(ro, "get_serp", {"store_id": "S01", "keyword": "protein bar", "day": "2026-11-14"})
    assert not err
    # 12 appears as a position and possibly a price digit; a "12pp" claim must still be flagged
    assert u("Organic share fell 12pp.", serp, TREND) == ["12pp"]
    assert u("Organic share fell 11.3pp.", serp, TREND) == []
    price = serp["rows"][0]["price"]
    assert u(f"The top listing costs ₹{price:g}.", serp) == []


def test_cross_call_gap_and_question_numbers():
    a = add_pct({"city": "Pune", "value": 0.38})
    b = add_pct({"city": "Bengaluru", "value": 0.30})
    assert u("Pune 38% vs Bengaluru 30%, a gap of 8pp.", a, b) == []
    assert u("Below 25%? No.", a, extra_texts=["are we below 25%?"]) == []
    assert u("Below 25%? No.", a) == ["25%"]


def test_null_values_and_strings():
    r = {"value": None, "value_pct": None, "note": "positions 9-20 were not measured", "latest_day": "2026-11-14"}
    assert verify("Not measured for positions 9-20 on Nov 9.", [r])["verified"]
    assert not verify("It was 0%.", [r])["verified"]
