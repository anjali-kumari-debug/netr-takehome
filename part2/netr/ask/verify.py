"""Check that every number in an answer appears in the tool results it was built from.

verify(answer_text, tool_results) -> {"verified": bool, "unverified_numbers": [...], "checked": [...]}

Choices (documented because they decide what "verified" means):
  * Not checked (masked out before extraction): dates (2026-11-11, 11/11, Nov 11, 11th November),
    years (19xx/20xx), store/product ids (S01, P001), positions and ranks ("position 3", "positions 9-20",
    "#1", "rank 12", "top 8", "slot 2", "page 2", "3rd"), and small counts (<= 14) followed by a count noun
    ("4 days", "2 stores", "both ad slots" has no digit anyway). Counts are usually the model counting list
    items; positions/dates are identifiers rather than measurements.
  * Units. A number written with % or pp is matched only against the PERCENT pool: fraction fields x 100
    (value, latest, prior7, baseline, now, coverage..., and any non-integer float in [0, 1]), fields already in
    percent (*_pct, delta_pp, *_pp), and numbers written with %/pp inside tool-result strings. This stops a
    wrong "fell 12pp" from matching position 12 or a price. A bare number matches either pool.
  * Rounding. A number written with d decimals matches a tool value within half a unit of the last digit
    (24% matches 24.31, 24.3% matches 24.31, 24% does not match 25.0). "15.2k" = 15,200 +/- 50.
  * Sign. Absolute values are compared, so "fell 16.5pp" matches delta_pp = -16.5.
  * Derived. The difference between the headline shares of two separate tool calls (e.g. Pune vs Bengaluru)
    is accepted, as is latest-vs-prior7 / baseline-vs-now within one object, since the system prompt allows
    quoting those gaps. Nothing else is derived.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

FRACTION_KEYS = {"value", "latest", "prior7", "baseline", "now", "coverage", "coverage_latest",
                 "prior_in_stock_rate"}
HEADLINE_KEYS = ("value", "latest", "prior7", "baseline", "now")
PCT_SUFFIXES = ("_pct", "_pp")
STRUCTURAL = {"position", "page", "total", "n_results", "measured_max_position", "measured_to_position",
              "pages_expected", "pages_ok", "best_organic_position", "best_sponsored_position", "n_cells",
              "observations", "listings", "cells", "days_oos", "monthly_searches", "impact", "n"}

_MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
_COUNT_NOUN = (r"(?:days?|stores?|keywords?|searches|cells?|slots?|cities|city|brands?|products?|skus?|"
               r"listings?|weeks?|times|competitors?|positions?|pages?)")
_MASKS = [
    r"\b\d{4}-\d{2}-\d{2}\b",                                   # ISO dates
    r"\b\d{1,2}/\d{1,2}(?:/\d{2,4})?\b",                        # 11/11, 11/11/2026
    rf"\b{_MONTH}\s+\d{{1,2}}(?:st|nd|rd|th)?(?:\s*(?:-|–|—|to)\s*\d{{1,2}}\b)?(?:,?\s+\d{{4}})?\b",  # Nov 11, Nov 8-14, 2026
    r"(?i)\b(?:prior|last|past|previous|trailing|latest|next|first)[\s-]+\d{1,2}[\s-]+(?:days?|weeks?)\b",  # "prior 7 days" windows
    r"(?i)\b\d{1,2}-(?:day|week)\b",                       # "7-day average"
    r"(?i)\b(?:not|isn't|is\s+not|never|rather\s+than)\s+(?:a\s+|an\s+)?0(?:\.0)?\s?%",  # "isn't a 0% share" (negated)
    rf"\b\d{{1,2}}(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}(?:\s+\d{{4}})?",  # 11 Nov, 11th of November
    r"\b(?:19|20)\d{2}\b",                                      # years
    r"\b[SP]\d{2,4}\b",                                         # ids
    r"(?i)(?:positions?|pos\.|ranks?|ranked|ranking|slots?|spots?|top|page|pages|#|no\.)\s*\d+"
    r"(?:\s*(?:-|–|—|to|and)\s*\d+)?",                          # positions / ranks / ranges of them
    r"\b\d+(?:st|nd|rd|th)\b",                                  # ordinals
    rf"(?i)\b(?:1[0-4]|[0-9])\s+(?:consecutive\s+|more\s+|other\s+|of\s+the\s+)?{_COUNT_NOUN}\b",  # small counts
]
_NUM = re.compile(r"(?<![\w.])[-−+]?₹?\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d+)?\s?([kK]\b)?\s?"
                  r"(%|pp\b|percentage points?\b|percent\b|pts?\b|points?\b)?")
_JOIN = re.compile(r"^\s*(?:%\s*)?(?:to|→|->|–|—|-|and|vs\.?|versus|from)\s*$")


def _mask(text: str) -> str:
    for m in _MASKS:
        text = re.sub(m, lambda x: " " * len(x.group(0)), text, flags=re.I)
    return text


def extract_numbers(text: str) -> list[dict]:
    """[{raw, value, decimals, unit: 'pct'|'plain', k}] in order of appearance (masked spans removed)."""
    t = _mask(text or "")
    out = []
    for m in _NUM.finditer(t):
        ip, dec, k, unit = m.group(1), m.group(2) or "", m.group(3), m.group(4)
        val = float(ip.replace(",", "") + dec)
        mult = 1000 if k else 1
        out.append({"raw": m.group(0).strip(), "value": val * mult, "decimals": len(dec) - 1 if dec else 0,
                    "unit": "pct" if unit else "plain", "mult": mult, "start": m.start(), "end": m.end()})
    # "from 41 to 24%" / "41–24%": a bare number joined to a percent inherits the unit
    for a, b in zip(out, out[1:]):
        if a["unit"] == "plain" and b["unit"] == "pct" and _JOIN.match(t[a["end"]:b["start"]] or " "):
            a["unit"] = "pct"
    return out


def _walk(obj: Any, key: str | None = None) -> Iterable[tuple[str | None, Any]]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from _walk(v, k)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk(v, key)
    else:
        yield key, obj


def build_pools(tool_results: list[Any], extra_texts: Iterable[str] = ()) -> tuple[set, set]:
    plain: set[float] = set()
    pct: set[float] = set()
    headline: list[float] = []
    for res in tool_results:
        if isinstance(res, str):
            try:
                res = json.loads(res)
            except ValueError:
                res = {"text": res}
        for k, v in _walk(res):
            if isinstance(v, bool) or v is None:
                continue
            if isinstance(v, (int, float)):
                v = float(v)
                plain.add(abs(v))
                if k and (k.endswith(PCT_SUFFIXES) or k == "delta_pp"):
                    pct.add(abs(v))
                elif (k in FRACTION_KEYS) or (k not in STRUCTURAL and 0 < abs(v) < 1 and v != int(v)):
                    pct.add(abs(v) * 100)
            elif isinstance(v, str):
                for n in extract_numbers(v):
                    (pct if n["unit"] == "pct" else plain).add(n["value"])
                    plain.add(n["value"])
        # derived: within-object gaps and cross-call headline gaps
        for obj in _objects(res):
            vals = [obj[h] for h in HEADLINE_KEYS if isinstance(obj.get(h), (int, float)) and not isinstance(obj.get(h), bool)]
            for i, a in enumerate(vals):
                for b in vals[i + 1:]:
                    pct.add(abs(a - b) * 100)
        if isinstance(res, dict):
            h = next((res[k] for k in ("value", "latest") if isinstance(res.get(k), (int, float))), None)
            if h is not None:
                headline.append(float(h))
    for i, a in enumerate(headline):
        for b in headline[i + 1:]:
            pct.add(abs(a - b) * 100)
    for t in extra_texts:
        for n in extract_numbers(t):
            plain.add(n["value"])
            pct.add(n["value"])
    return plain, pct


def _objects(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _objects(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _objects(v)


def _matches(n: dict, pool: set) -> bool:
    tol = 0.5 * (10 ** -n["decimals"]) * n["mult"] + 1e-9
    return any(abs(n["value"] - p) <= tol for p in pool)


def verify(answer_text: str, tool_results: list[Any], extra_texts: Iterable[str] = ()) -> dict:
    """extra_texts: e.g. the user's question, whose own numbers may be echoed back."""
    plain, pct = build_pools(tool_results, extra_texts)
    bad, checked = [], []
    for n in extract_numbers(answer_text):
        checked.append(n["raw"])
        ok = _matches(n, pct) if n["unit"] == "pct" else (_matches(n, plain) or _matches(n, pct))
        if not ok:
            bad.append(n["raw"])
    return {"verified": not bad, "unverified_numbers": bad, "checked": checked}
