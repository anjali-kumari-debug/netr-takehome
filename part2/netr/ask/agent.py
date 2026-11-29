"""Ask-box agent: answer(question, history, conn) -> dict in the POST /api/ask shape (CONTRACT §5).

One tool loop for every provider: at most MAX_ROUNDS rounds of tool calls, then a forced final answer.
The final answer is checked by verify.py against every tool result; if numbers don't trace back, the model
gets one repair turn naming them, and the response reports whatever is still unverified.
"""
from __future__ import annotations

import json
from typing import Any

from netr.ask import tools as T
from netr.ask.llm import LLMConfigError, LLMError, get_provider
from netr.ask.verify import verify
from netr.db import BRAND

MAX_ROUNDS = 6
MAX_RESULT_CHARS = 30000
MAX_HISTORY = 10


def system_prompt(conn) -> str:
    scope = T.list_scope(conn)
    ld = scope["latest_day"]
    wk = scope["this_week"] or {}
    return f"""You are {BRAND}'s shelf analyst. A {BRAND} brand manager asks questions about how {BRAND} shows up in
search on QuickShelf, a quick-commerce app. Answer only from the tools.

Data facts:
- The data covers {scope['days']['first']} to {ld}. The latest day is {ld}. "Today", "yesterday" and "now" all mean {ld}.
  "This week" means {wk.get('day_from')} to {wk.get('day_to')} (the latest 7 days). Never use the wall clock.
- Cities: {', '.join(scope['cities'])}. The first screen is positions 1-8. Shares are weighted by monthly searches.
- Some stores are duplicates of another store. Tools already count them once. Never add them up as separate stores.

Rules:
1. Use ONLY numbers that appear in tool results, quoted as given. Write percentages as whole numbers or with 1 decimal
   (prefer the *_pct fields; delta_pp is already in percentage points). Do no arithmetic of your own except quoting
   the gap between two shares you fetched. Write changes as e.g. "−2.7pp" (with the unit) and never print raw
   field names such as delta_pp or prior7.
2. Keep organic (earned) and sponsored (paid) separate. Never combine them into one number.
3. If a value is null or a note says "not measured", say "not measured" and give the reason. Never call it 0.
   "Measured, no results" means the search returned no products. That is not a 0% share.
4. Before blaming a competitor for a drop, check stock (get_stock_alerts / get_stock) and our ads (sponsored).
   For any question about ads, sponsored slots or a drop, also call get_competitor_shifts and say who holds or
   gained those slots (e.g. a competitor taking both ad slots).
5. Start with the answer, then the key evidence. Use at most 120 words. Name stores by name (with id if useful) and
   give dates as e.g. Nov 11.
6. The data has search rank, organic/sponsored, price, MRP and in-stock flags for QuickShelf only. If asked about
   sales, revenue, orders, other apps (Blinkit, Zepto, Instamart...), forecasts or the future, say you don't have
   that data and say what data you do have. Don't guess.
7. Start with list_scope if you need ids, names or day ranges. Prefer the specific tools over query_sql."""


def _history(history: list[dict] | None) -> list[dict]:
    out = []
    for h in (history or [])[-MAX_HISTORY:]:
        role, content = h.get("role"), h.get("content")
        if role in ("user", "assistant") and isinstance(content, str) and content.strip():
            out.append({"role": role, "content": content})
    while out and out[0]["role"] != "user":
        out.pop(0)
    # strict alternation: merge consecutive same-role turns
    merged: list[dict] = []
    for m in out:
        if merged and merged[-1]["role"] == m["role"]:
            merged[-1] = {"role": m["role"], "content": merged[-1]["content"] + "\n\n" + m["content"]}
        else:
            merged.append(m)
    if merged and merged[-1]["role"] == "user":
        merged.append({"role": "assistant", "content": "(no answer)"})
    return merged


def _dump(result: Any) -> str:
    """Serialise a tool result for the model; if too big, halve its longest list until it fits
    (always valid JSON) and mark it truncated."""
    s = json.dumps(result, default=str, ensure_ascii=False)
    if len(s) <= MAX_RESULT_CHARS or not isinstance(result, dict):
        return s if len(s) <= MAX_RESULT_CHARS else json.dumps({"error": "result too large", "truncated": True})
    r = json.loads(s)
    while len(s) > MAX_RESULT_CHARS:
        lists = [(len(json.dumps(v, ensure_ascii=False)), d, k) for d in [r] + [v for v in r.values() if isinstance(v, dict)]
                 for k, v in d.items() if isinstance(v, list) and len(v) > 1]
        if not lists:
            return json.dumps({"error": "result too large", "truncated": True})
        _, d, k = max(lists, key=lambda t: t[0])
        d[k] = d[k][: len(d[k]) // 2]
        r["truncated"] = True
        r["truncation_note"] = "list(s) shortened to fit; narrow the filter (store, product, day) for the rest"
        s = json.dumps(r, ensure_ascii=False)
    return s


def _resp(answer, latest_day, calls, provider, model, error=None, v=None) -> dict:
    v = v or {"verified": False, "unverified_numbers": []}
    return {"answer": answer, "verified": bool(v["verified"]), "unverified_numbers": v["unverified_numbers"],
            "latest_day": latest_day, "tool_calls": calls, "provider": provider, "model": model, "error": error}


def answer(question: str, history: list[dict] | None, conn, provider=None) -> dict:
    latest = T.latest_day(conn)
    try:
        provider = provider or get_provider()
    except LLMConfigError as e:
        return _resp(f"The ask-box has no model configured. {e}", latest, [], None, None, error=str(e))
    pname = getattr(provider, "name", type(provider).__name__)
    model = getattr(provider, "model", None)
    system = system_prompt(conn)
    specs = T.tool_specs()
    messages = _history(history) + [{"role": "user", "content": question}]
    calls: list[dict] = []
    results: list[Any] = []
    final = None
    try:
        for rnd in range(MAX_ROUNDS + 1):
            r = provider.complete(system, messages, specs, tool_choice="none" if rnd == MAX_ROUNDS else "auto")
            model = r.get("model") or model
            if not r["tool_calls"] or rnd == MAX_ROUNDS:
                final = r
                break
            messages.append({"role": "assistant", "content": r.get("text"), "tool_calls": r["tool_calls"],
                             "raw": r.get("raw")})
            tr = []
            for c in r["tool_calls"]:
                res, is_err = T.run_tool(conn, c["name"], c["input"])
                calls.append({"name": c["name"], "args": c["input"], "result": res, "is_error": is_err})
                if not is_err:
                    results.append(res)
                tr.append({"id": c["id"], "name": c["name"], "content": _dump(res), "is_error": is_err})
            messages.append({"role": "tool", "results": tr})
        text = (final or {}).get("text") or "I couldn't produce an answer from the data."
        v = verify(text, results, extra_texts=[question])
        if not v["verified"] and final is not None:
            messages.append({"role": "assistant", "content": text, "tool_calls": [], "raw": final.get("raw")})
            messages.append({"role": "user", "content":
                             "Automatic check: these numbers in your answer do not appear in any tool result: "
                             f"{', '.join(v['unverified_numbers'])}. Rewrite the answer using only numbers exactly "
                             "as they appear in the tool results (or drop them). Reply with the full answer only."})
            r2 = provider.complete(system, messages, specs, tool_choice="none")
            if r2.get("text"):
                v2 = verify(r2["text"], results, extra_texts=[question])
                if len(v2["unverified_numbers"]) <= len(v["unverified_numbers"]):
                    text, v = r2["text"], v2
        return _resp(text, latest, calls, pname, model, v=v)
    except LLMConfigError as e:
        return _resp(f"The ask-box has no usable model. {e}", latest, calls, pname, model, error=str(e))
    except LLMError as e:
        return _resp(f"The model call failed: {e}", latest, calls, pname, model, error=str(e))
    except Exception as e:  # SDK/API errors: report, don't 500
        return _resp(f"The model call failed: {type(e).__name__}: {e}", latest, calls, pname, model,
                     error=f"{type(e).__name__}: {e}")
