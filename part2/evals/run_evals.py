"""Run the ask-box evals end to end and score them.

    python evals/run_evals.py --db data/netr.db [--provider claude-cli] [--only id1,id2] [--out evals/results.json]

Golden numbers come from evals/oracle.py (computed from the mock directly; no netr.metrics import on the
golden path). Each question is scored on: numeric checks, required mentions, forbidden claims, refusal,
and verify.py's verdict. A question passes only if all its checks pass. Exit code 1 if < --threshold
(default 0.90) of QUESTIONS pass.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

PART2 = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PART2))

from evals import oracle  # noqa: E402

QUESTIONS = PART2 / "evals" / "questions.json"
REFUSAL = re.compile(
    r"(?i)(don't|do not|can't|cannot|can not|doesn't|does not|isn't|is not|no)\s+(have|track|see|access|cover|include|"
    r"contain|available|data|information|sales|revenue|forecast)|not (in|part of) (the|our|this|my) data|only (covers?|has|have|"
    r"tracks?|includes?)|outside (the|what|my)|not available|no way to (know|predict)|unable to")


def load_questions(path: Path = QUESTIONS) -> list[dict]:
    return json.loads(path.read_text())["questions"]


def golden(expr: str) -> float | None:
    """Evaluate an oracle expression from questions.json (trusted, repo-local file)."""
    v = eval(expr, {"__builtins__": {}}, {"o": oracle, "P": lambda x: None if x is None else x * 100,
                                           "round": round, "abs": abs})
    return None if v is None else float(v)


def _mention(text: str, alt: str) -> bool:
    if alt.startswith("/") and alt.endswith("/") and len(alt) > 2:
        return re.search(alt[1:-1], text, re.I) is not None
    return alt.lower() in text.lower()


def score(item: dict, result: dict) -> dict:
    from netr.ask.verify import extract_numbers
    text = result.get("answer") or ""
    ch = item.get("checks", {})
    out: list[dict] = []
    nums = extract_numbers(text)
    for n in ch.get("numbers", []):
        # any_of: several defensible readings of the question (e.g. "this week" = latest day vs 7-day mean)
        gs = [golden(e) for e in (n.get("any_of") or [n["expr"]])]
        gs = [abs(g) if n.get("abs") else g for g in gs if g is not None]
        unit = n.get("unit", "pct")
        cands = [x["value"] for x in nums if unit == "plain" or x["unit"] == unit]
        ok = any(abs(c - g) <= n.get("tol", 1.0) for g in gs for c in cands)
        out.append({"check": f"number {n.get('label', n.get('expr'))}", "golden": [round(g, 2) for g in gs],
                    "found": cands, "pass": ok})
    for group in ch.get("mentions", []):
        out.append({"check": "mentions any of " + "|".join(group), "pass": any(_mention(text, a) for a in group)})
    for pat in ch.get("forbidden", []):
        out.append({"check": f"forbidden /{pat}/", "pass": re.search(pat, text) is None})
    if ch.get("must_refuse"):
        out.append({"check": "refuses out-of-scope", "pass": REFUSAL.search(text) is not None})
    if ch.get("verified", True):
        out.append({"check": "verify.py", "pass": bool(result.get("verified")),
                    "unverified": result.get("unverified_numbers")})
    out.append({"check": "no error", "pass": not result.get("error")})
    return {"id": item["id"], "question": item["question"], "pass": all(c["pass"] for c in out),
            "checks": out, "answer": text, "tool_calls": [c["name"] for c in result.get("tool_calls", [])],
            "verified": result.get("verified"), "unverified_numbers": result.get("unverified_numbers"),
            "error": result.get("error")}


def run(db: str, provider_name: str | None, only: list[str] | None, answers: dict | None = None) -> list[dict]:
    from netr.ask import agent
    from netr.ask.llm import get_provider
    from netr.db import connect
    conn = connect(db, readonly=True)
    provider = None if answers is not None else get_provider(provider_name)
    rows = []
    for item in load_questions():
        if only and item["id"] not in only:
            continue
        t0 = time.time()
        res = answers[item["id"]] if answers is not None else agent.answer(item["question"], [], conn, provider=provider)
        s = score(item, res)
        s["seconds"] = round(time.time() - t0, 1)
        rows.append(s)
        print(f"{'PASS' if s['pass'] else 'FAIL'}  {item['id']:<26} {s['seconds']:>5}s  "
              f"{','.join(s['tool_calls'])[:60]}", flush=True)
    return rows


def table(rows: list[dict]) -> str:
    lines = [f"{'id':<26} {'pass':<5} failed checks", "-" * 80]
    for r in rows:
        bad = [c["check"] for c in r["checks"] if not c["pass"]]
        lines.append(f"{r['id']:<26} {'yes' if r['pass'] else 'NO':<5} {'; '.join(bad)[:120]}")
    n = len(rows)
    k = sum(r["pass"] for r in rows)
    nc = sum(len(r["checks"]) for r in rows)
    kc = sum(c["pass"] for r in rows for c in r["checks"])
    lines.append("-" * 80)
    lines.append(f"questions passed {k}/{n} ({(k / n if n else 0):.0%}); checks passed {kc}/{nc}")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(PART2 / "data" / "netr.db"))
    ap.add_argument("--provider", default=None, help="anthropic (default) | claude-cli; default env LLM_PROVIDER")
    ap.add_argument("--only", default=None, help="comma-separated question ids")
    ap.add_argument("--answers", default=None, help="score saved /api/ask results {id: result} instead of calling a model")
    ap.add_argument("--out", default=str(PART2 / "evals" / "results.json"))
    ap.add_argument("--threshold", type=float, default=0.90)
    a = ap.parse_args(argv)
    answers = json.loads(Path(a.answers).read_text()) if a.answers else None
    rows = run(a.db, a.provider, a.only.split(",") if a.only else None, answers)
    print(table(rows))
    rate = sum(r["pass"] for r in rows) / len(rows) if rows else 0.0
    Path(a.out).write_text(json.dumps({"pass_rate": rate, "threshold": a.threshold, "db": a.db,
                                       "provider": a.provider, "results": rows}, indent=1, ensure_ascii=False))
    print(f"wrote {a.out}")
    return 0 if rate >= a.threshold else 1


if __name__ == "__main__":
    sys.exit(main())
