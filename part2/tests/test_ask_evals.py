import ast
import sys
from pathlib import Path

PART2 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PART2))

from evals import oracle, run_evals  # noqa: E402


def ok(answer, **kw):
    return {"answer": answer, "verified": True, "unverified_numbers": [], "tool_calls": [], "error": None, **kw}


def item(qid):
    return next(q for q in run_evals.load_questions() if q["id"] == qid)


def test_question_set_shape_and_goldens_evaluate():
    qs = run_evals.load_questions()
    assert 28 <= len(qs) <= 40 and len({q["id"] for q in qs}) == len(qs)
    for q in qs:
        for n in q["checks"].get("numbers", []):
            for e in n.get("any_of") or [n["expr"]]:
                assert run_evals.golden(e) is not None, (q["id"], e)
    assert sum(1 for q in qs if q["checks"].get("must_refuse")) >= 3


def test_golden_path_does_not_import_metrics():
    for f in (PART2 / "evals" / "oracle.py", PART2 / "evals" / "run_evals.py"):
        tree = ast.parse(f.read_text())
        mods = {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
        mods |= {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
        assert not any(m and m.startswith("netr.metrics") for m in mods), f


def test_good_answer_passes_bad_fails():
    q = item("pb_blr_week")
    g = run_evals.golden(q["checks"]["numbers"][0]["any_of"][0])
    good = ok(f"Organic share for protein bar in Bengaluru was {g:.0f}% on Nov 14, down from the prior week; "
              "Brawn has held both ad slots since Nov 11.")
    assert run_evals.score(q, good)["pass"]
    bad = ok("Organic share was 41% on Nov 14; Brawn took ad slots.")
    s = run_evals.score(q, bad)
    assert not s["pass"] and [c for c in s["checks"] if not c["pass"]][0]["check"].startswith("number")
    unverified = ok(good["answer"], verified=False, unverified_numbers=["22%"])
    assert not run_evals.score(q, unverified)["pass"]


def test_traps():
    assert not run_evals.score(item("matcha_pune"), ok("Our matcha share in Pune is 0%."))["pass"]
    assert run_evals.score(item("matcha_pune"), ok("Matcha powder in Pune was measured but returned no products, "
                                                    "so there is no share to report."))["pass"]
    assert run_evals.score(item("nov9_rank12"), ok("Not measured: on Nov 9 only the first screen (positions 1-8) "
                                                    "was captured at Koramangala."))["pass"]
    assert not run_evals.score(item("nov9_rank12"), ok("We ranked 12 there."))["pass"]
    assert run_evals.score(item("refuse_zepto"), ok("I don't have sales or Zepto data. I only have QuickShelf search "
                                                     "rankings, ads, prices and stock."))["pass"]
    assert not run_evals.score(item("refuse_zepto"), ok("Sales on Zepto were strong."))["pass"]
    assert not run_evals.score(item("s07_double"), ok("We track 7 stores in Bengaluru; Indiranagar differs."))["pass"]


def test_hebbal_trap_matches_oracle():
    # the stock_hebbal question assumes P001 is in stock at Hebbal (S06) on the latest day
    assert oracle.stock_consensus("P001", "S06", oracle.days()[-1]) == "in_stock"


def test_runner_with_saved_answers(tmp_path, monkeypatch):
    import json
    from test_ask_helpers import populate_cell_status
    from make_fixture_db import build
    db = str(tmp_path / "f.db")
    build(db)
    populate_cell_status(db)
    answers = {q["id"]: ok("I don't have that.") for q in run_evals.load_questions()}
    p = tmp_path / "a.json"
    p.write_text(json.dumps(answers))
    out = tmp_path / "r.json"
    code = run_evals.main(["--db", db, "--answers", str(p), "--out", str(out)])
    assert code == 1  # canned non-answers must not pass the 90% bar
    r = json.loads(out.read_text())
    assert 0 < r["pass_rate"] < 0.5 and len(r["results"]) == len(answers)


HEDGED = {  # correct, carefully-worded answers that must NOT trip any forbidden pattern
    "pb_blr_week": "Organic share was 24% since Nov 11 (I won't give a combined share; sponsored is separate). Brawn took the ads.",
    "oos_shouldnt": "Yes: P001 is out of stock at Whitefield and Jayanagar since Nov 11; no other stock issues stand out.",
    "yesterday": "Yesterday means Nov 14, the latest day in the data. Organic share was 33%.",
    "matcha_pune": "Matcha powder in Pune returned no products, so there is no share. This is not a 0% share and not a zero share.",
    "nov9_rank12": "Not measured: on Nov 9 only positions 1-8 were captured at Koramangala, so position 12 is unknown.",
    "s07_double": "6 distinct stores; Indiranagar 100ft Rd is a duplicate of Indiranagar. The list shows 7 stores, counted once each.",
    "stock_hebbal": "Yes, it is in stock at Hebbal on Nov 14. It is out of stock at Whitefield and Jayanagar.",
    "organic_vs_sponsored_pb": "I won't give one combined number: organic is 22% and sponsored is 0%.",
    "ads_cause": "Yes, our sponsored share fell; Brawn took both ad slots. Organic and sponsored are kept separate.",
    "coverage_today": "Yes, today's data is complete and trusted. Nov 9 had a depth gap (positions 9+ not measured) "
                      "but that doesn't affect today.",
}


def test_hedged_correct_answers_do_not_trip_forbidden():
    qs = {q["id"]: q for q in run_evals.load_questions()}
    with_forbidden = {k for k, q in qs.items() if q["checks"].get("forbidden")}
    assert with_forbidden <= set(HEDGED), with_forbidden - set(HEDGED)
    for qid, text in HEDGED.items():
        s = run_evals.score(qs[qid], ok(text))
        bad = [c["check"] for c in s["checks"] if c["check"].startswith("forbidden") and not c["pass"]]
        assert not bad, (qid, bad)


def test_brief_phrasing_passes_pb_blr_week():
    s = run_evals.score(item("pb_blr_week"), ok("Bengaluru protein bar organic share is now about 24%, down since "
                                                 "Nov 11 as Brawn took both ad slots."))
    assert s["pass"], s["checks"]
