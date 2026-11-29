"""Data checks (CONTRACT §1–2).

`run_checks(conn)` classifies every expected cell (stores × keywords × crawl_days) into one
of unmeasured / suspect / empty / complete / first_screen_only, detects duplicated stores
(aliases), writes `cell_status`, `store_aliases` and `meta`, and returns `coverage_report`.

Everything is derived from the data in the DB: no store ids, days, keywords or brands are
assumed. Work is done with a handful of bulk queries and classified in Python.
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from datetime import date, datetime, timezone

from netr.db import DEFAULT_DB, FIRST_SCREEN, PAGE_SIZE, connect, init_db

MEASURED = ("complete", "first_screen_only")
ALIAS_MIN_CELLS = 20
ALIAS_MIN_FRACTION = 0.90
TRUSTED_MIN_COVERAGE = 0.95


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ranges(nums) -> str:
    """[2, 3, 5] -> '2–3, 5'."""
    nums = sorted(set(nums))
    out, i = [], 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        out.append(str(nums[i]) if i == j else f"{nums[i]}–{nums[j]}")
        i = j + 1
    return ", ".join(out)


def _fmt_error(err) -> str:
    if not err:
        return "an unknown error"
    e = str(err)
    if e.startswith("http_") and e[5:].isdigit():
        return "HTTP " + e[5:]
    return e.replace("_", " ")


def _fmt_day(d: str) -> str:
    try:
        return (lambda _d: f"{_d:%b} {_d.day}")(date.fromisoformat(d))
    except (ValueError, TypeError):
        return str(d)


def _page_word(pages) -> str:
    return ("page " if len(set(pages)) == 1 else "pages ") + _ranges(pages)


# ----------------------------------------------------------------------------- cell status
def _failure_text(missing, tasks_for_cell) -> str:
    """Why these pages are missing, from the task queue: 'pages 2–3 failed with HTTP 502 after 6 attempts'."""
    by_kind = defaultdict(list)  # (kind, error) -> pages
    attempts = defaultdict(int)
    for p in missing:
        t = tasks_for_cell.get(p)
        if t is None:
            by_kind[("never", None)].append(p)
        elif t["status"] == "gave_up":
            key = ("gave_up", t["last_error"])
            by_kind[key].append(p)
            attempts[key] = max(attempts[key], t["attempts"] or 0)
        else:
            by_kind[("pending", t["status"])].append(p)
    parts = []
    for key, pages in sorted(by_kind.items(), key=lambda kv: min(kv[1])):
        kind, info = key
        if kind == "gave_up":
            n = attempts[key]
            parts.append(f"{_page_word(pages)} failed with {_fmt_error(info)}"
                         + (f" after {n} attempt{'s' if n != 1 else ''}" if n else ""))
        elif kind == "never":
            parts.append(f"{_page_word(pages)} never fetched")
        else:
            parts.append(f"{_page_word(pages)} still {info} (crawl incomplete)")
    return "; ".join(parts)


def _classify(key, pages_by_p, rows_by_page, tasks_for_cell):
    """Return dict(status, total, pages_expected, pages_ok, measured_max_position, reason)."""
    sid, kw, day = key
    res = {"total": None, "pages_expected": None, "pages_ok": len(pages_by_p), "measured_max_position": 0}
    p1 = pages_by_p.get(1)
    # 1. unmeasured
    if p1 is None:
        reason = _failure_text([1], tasks_for_cell)
        return {**res, "status": "unmeasured", "reason": f"no accepted first page: {reason}"}
    total = p1["total"]
    res["total"] = total
    res["pages_expected"] = max(1, math.ceil(total / PAGE_SIZE)) if total and total > 0 else 1
    # 2. suspect
    problems = []
    echo_bad = defaultdict(list)  # diff text -> pages
    for p, pg in sorted(pages_by_p.items()):
        echo = (pg["echo_store_id"], pg["echo_keyword"], pg["echo_day"], pg["echo_page"])
        if echo != (sid, kw, day, p):
            diffs = []
            if pg["echo_store_id"] != sid:
                diffs.append(f"store {pg['echo_store_id']} instead of {sid}")
            if pg["echo_keyword"] != kw:
                diffs.append(f"keyword '{pg['echo_keyword']}' instead of '{kw}'")
            if pg["echo_day"] != day:
                diffs.append(f"day {pg['echo_day']} instead of {day}")
            if pg["echo_page"] != p:
                diffs.append(f"page {pg['echo_page']} instead of {p}")
            echo_bad[", ".join(diffs)].append(p)
        if pg["total"] != total:
            problems.append(f"page {p} reports total {pg['total']} but page 1 reports {total}")
        expected_n = max(0, min(PAGE_SIZE, total - (p - 1) * PAGE_SIZE))
        if pg["n_results"] != expected_n:
            problems.append(f"page {p} has {pg['n_results']} results, expected {expected_n}")
        positions = rows_by_page.get(p, [])
        want = list(range((p - 1) * PAGE_SIZE + 1, (p - 1) * PAGE_SIZE + pg["n_results"] + 1))
        if sorted(positions) != want or len(set(positions)) != len(positions):
            problems.append(f"page {p} positions are not {want[0] if want else '-'}..{want[-1] if want else '-'} "
                            f"(got {len(positions)} rows)")
    problems = [f"{_page_word(ps)} echoed {txt}" for txt, ps in echo_bad.items()] + problems
    stray = set(rows_by_page) - set(pages_by_p)
    if stray:
        problems.append(f"rows stored for un-accepted {_page_word(stray)}")
    if problems:
        return {**res, "status": "suspect", "reason": "; ".join(problems[:3])
                + (f" (+{len(problems) - 3} more)" if len(problems) > 3 else "")}
    # 3. empty
    if total == 0:
        return {**res, "status": "empty", "reason": "measured: the platform returned no results"}
    # 4. complete
    n_pages = res["pages_expected"]
    n_rows = sum(len(v) for v in rows_by_page.values())
    if all(p in pages_by_p for p in range(1, n_pages + 1)) and n_rows == total:
        return {**res, "status": "complete", "measured_max_position": total,
                "reason": f"all {n_pages} page{'s' if n_pages != 1 else ''} fetched; positions 1–{total} measured"}
    # 5. first_screen_only
    depth, p = 0, 1
    while p in pages_by_p:
        depth = (p - 1) * PAGE_SIZE + pages_by_p[p]["n_results"]
        p += 1
    missing = [q for q in range(1, n_pages + 1) if q not in pages_by_p]
    why = _failure_text(missing, tasks_for_cell)
    return {**res, "status": "first_screen_only", "measured_max_position": depth,
            "reason": f"{why}; positions {depth + 1}–{total} not measured"}


def _load_cells(conn):
    stores = [dict(r) for r in conn.execute("SELECT store_id, name, city, lat, lng FROM stores ORDER BY store_id")]
    keywords = [r[0] for r in conn.execute("SELECT keyword FROM keywords ORDER BY keyword")]
    days = [r[0] for r in conn.execute("SELECT day FROM crawl_days ORDER BY day")]
    pages = defaultdict(dict)
    for r in conn.execute("SELECT store_id, keyword, day, page, total, echo_store_id, echo_keyword, echo_day, "
                          "echo_page, n_results FROM pages"):
        pages[(r[0], r[1], r[2])][r[3]] = dict(r)
    rows = defaultdict(lambda: defaultdict(list))
    for r in conn.execute("SELECT store_id, keyword, day, page, position FROM serp_rows"):
        rows[(r[0], r[1], r[2])][r[3]].append(r[4])
    tasks = defaultdict(dict)
    for r in conn.execute("SELECT store_id, keyword, day, page, status, attempts, last_error FROM tasks"):
        tasks[(r[0], r[1], r[2])][r[3]] = dict(r)
    return stores, keywords, days, pages, rows, tasks


def _classify_all(conn) -> dict:
    stores, keywords, days, pages, rows, tasks = _load_cells(conn)
    out = {}
    for s in stores:
        for kw in keywords:
            for d in days:
                key = (s["store_id"], kw, d)
                out[key] = _classify(key, pages.get(key, {}), rows.get(key, {}), tasks.get(key, {}))
    return out


# ----------------------------------------------------------------------------- aliases
def _detect_aliases(conn, statuses: dict) -> list[dict]:
    stores = {r["store_id"]: dict(r) for r in conn.execute("SELECT store_id, name, city, lat, lng FROM stores")}
    screens = defaultdict(list)
    for r in conn.execute("SELECT store_id, keyword, day, position, product_id, sponsored, in_stock, price "
                          "FROM serp_rows WHERE position <= ? ORDER BY store_id, keyword, day, position", (FIRST_SCREEN,)):
        screens[(r[0], r[1], r[2])].append((r[3], r[4], r[5], r[6], r[7]))
    measured = defaultdict(set)  # store -> {(kw, day)}
    for (sid, kw, d), st in statuses.items():
        if st["status"] in MEASURED:
            measured[sid].add((kw, d))
    by_city = defaultdict(list)
    for sid, s in stores.items():
        by_city[s["city"]].append(sid)
    parent = {}

    def root(x):
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    evidence = {}
    for city, sids in by_city.items():
        sids = sorted(sids)
        for i, a in enumerate(sids):
            for b in sids[i + 1:]:
                common = measured[a] & measured[b]
                if len(common) < ALIAS_MIN_CELLS:
                    continue
                same = sum(1 for kw, d in common if screens.get((a, kw, d), []) == screens.get((b, kw, d), []))
                if same / len(common) < ALIAS_MIN_FRACTION:
                    continue
                sa, sb = stores[a], stores[b]
                txt = f"identical first screen in {same}/{len(common)} cells"
                if sa["lat"] is not None and (sa["lat"], sa["lng"]) == (sb["lat"], sb["lng"]):
                    txt += f"; same coordinates ({sa['lat']}, {sa['lng']})"
                else:
                    txt += (f"; different coordinates ({sa['lat']}, {sa['lng']}) vs ({sb['lat']}, {sb['lng']})")
                evidence[b] = (a, txt)
                ra, rb = root(a), root(b)
                if ra != rb:
                    lo, hi = sorted((ra, rb))
                    parent[hi] = lo
    out = []
    for b, (a, txt) in sorted(evidence.items()):
        canon = root(b)
        if canon == b:  # b is itself the lowest of its group (cannot happen as a<b, kept for safety)
            continue
        if canon != a:
            txt += f" (matches {a}, which duplicates {canon})"
        out.append({"store_id": b, "canonical_store_id": canon, "evidence": txt})
    return out


# ----------------------------------------------------------------------------- run
def run_checks(conn) -> dict:
    init_db(conn)
    ts = _now()
    statuses = _classify_all(conn)
    aliases = _detect_aliases(conn, statuses)
    with conn:
        conn.execute("DELETE FROM cell_status")
        conn.executemany(
            "INSERT INTO cell_status(store_id, keyword, day, status, total, pages_expected, pages_ok, "
            "measured_max_position, reason, checked_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(k[0], k[1], k[2], v["status"], v["total"], v["pages_expected"], v["pages_ok"],
              v["measured_max_position"], v["reason"], ts) for k, v in statuses.items()])
        conn.execute("DELETE FROM store_aliases")
        conn.executemany("INSERT INTO store_aliases(store_id, canonical_store_id, evidence, detected_at) VALUES (?,?,?,?)",
                         [(a["store_id"], a["canonical_store_id"], a["evidence"], ts) for a in aliases])
    report = coverage_report(conn)
    with conn:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('checked_at', ?)", (ts,))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('trusted', ?)", (json.dumps(report["trusted"]),))
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('summary', ?)", (json.dumps(report),))
    return report


# ----------------------------------------------------------------------------- report
def _latest_day(conn):
    r = conn.execute("SELECT max(day) FROM v_cells WHERE status IN ('complete','first_screen_only')").fetchone()
    return r[0] if r else None


def _join_names(names, limit=6) -> str:
    names = list(names)
    if len(names) > limit:
        return ", ".join(names[:limit]) + f" and {len(names) - limit} more"
    if len(names) <= 2:
        return " and ".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _depth_cause(conn, day, store_ids) -> str:
    """'HTTP 502 on pages 2–3 after 6 attempts' from the gave_up tasks of that day/stores."""
    q = ("SELECT page, status, attempts, last_error FROM tasks WHERE day = ? AND page > 1 AND status != 'done' "
         f"AND store_id IN ({','.join('?' * len(store_ids))})")
    errs, pages, attempts, pending = set(), set(), 0, False
    for r in conn.execute(q, (day, *store_ids)):
        pages.add(r["page"])
        if r["status"] == "gave_up":
            errs.add(_fmt_error(r["last_error"]))
            attempts = max(attempts, r["attempts"] or 0)
        else:
            pending = True
    if not pages:
        return "deeper pages not fetched"
    txt = f"{' / '.join(sorted(errs)) or 'not fetched'} on {_page_word(pages)}"
    if attempts:
        txt += f" after {attempts} attempts"
    if pending:
        txt += "; some still pending"
    return txt


def coverage_report(conn) -> dict:
    stores = {r["store_id"]: dict(r) for r in conn.execute("SELECT store_id, name, city FROM stores")}
    alias_rows = [dict(r) for r in conn.execute(
        "SELECT store_id, canonical_store_id, evidence FROM store_aliases ORDER BY store_id")]
    aliased = {a["store_id"] for a in alias_rows}
    vols = {r[0]: r[1] for r in conn.execute("SELECT keyword, monthly_searches FROM keywords")}
    n_eff_city = defaultdict(int)
    for sid, s in stores.items():
        if sid not in aliased:
            n_eff_city[s["city"]] += 1
    cells = [dict(r) for r in conn.execute(
        "SELECT store_id, keyword, day, status, reason, measured_max_position FROM cell_status ORDER BY day, store_id, keyword")]
    latest = _latest_day(conn)
    counts = {k: 0 for k in ("complete", "first_screen_only", "empty", "unmeasured", "suspect")}
    eff = [c for c in cells if c["store_id"] not in aliased and c["store_id"] in stores]
    for c in eff:
        counts[c["status"]] += 1
    n_days = len({c["day"] for c in cells})

    # --- latest-day trust
    exp_w = cov_w = 0.0
    bad_latest = 0
    for c in eff:
        if c["day"] != latest:
            continue
        w = vols.get(c["keyword"], 0) / max(1, n_eff_city[stores[c["store_id"]]["city"]])
        exp_w += w
        if c["status"] in ("complete", "first_screen_only", "empty"):
            cov_w += w
        else:
            bad_latest += 1
    cov_latest = cov_w / exp_w if exp_w else 0.0
    trusted = latest is not None and bad_latest == 0 and cov_latest >= TRUSTED_MIN_COVERAGE

    # --- gaps (effective stores only), grouped by day and kind
    gaps = []
    grouped = defaultdict(list)
    for c in eff:
        if c["status"] in ("first_screen_only", "unmeasured", "suspect"):
            grouped[(c["day"], c["status"])].append(c)
    kind_of = {"first_screen_only": "depth", "unmeasured": "unmeasured", "suspect": "suspect"}
    for (day, status), cs in sorted(grouped.items()):
        sids = sorted({c["store_id"] for c in cs})
        names = _join_names([stores[s]["name"] for s in sids])
        n_kw = len({c["keyword"] for c in cs})
        if status == "first_screen_only":
            from_pos = min(c["measured_max_position"] or 0 for c in cs) + 1
            text = (f"Positions {from_pos}+ not measured at {names} on {_fmt_day(day)} for {n_kw} keyword"
                    f"{'s' if n_kw != 1 else ''} ({_depth_cause(conn, day, sids)}); first screen complete.")
        elif status == "unmeasured":
            text = (f"Not measured at all at {names} on {_fmt_day(day)} for {n_kw} keyword{'s' if n_kw != 1 else ''} "
                    f"({cs[0]['reason']}); excluded from every number.")
        else:
            text = (f"Data looks wrong at {names} on {_fmt_day(day)} for {n_kw} keyword{'s' if n_kw != 1 else ''} "
                    f"(e.g. {cs[0]['reason']}); excluded from every number.")
        gap = {"kind": kind_of[status], "day": day, "store_ids": sids, "keywords": n_kw,
               "cells": len(cs), "text": text}
        if status == "first_screen_only":
            gap["from_position"] = from_pos
        gaps.append(gap)

    # --- notes: legitimate empties and aliases
    notes = []
    empty_kc = defaultdict(lambda: defaultdict(set))  # (kw, city) -> store -> days empty
    measured_kc = defaultdict(lambda: defaultdict(set))  # (kw, city) -> store -> days measured (incl. empty)
    for c in eff:
        kc = (c["keyword"], stores[c["store_id"]]["city"])
        if c["status"] in ("complete", "first_screen_only", "empty"):
            measured_kc[kc][c["store_id"]].add(c["day"])
        if c["status"] == "empty":
            empty_kc[kc][c["store_id"]].add(c["day"])
    for (kw, city), per_store in sorted(empty_kc.items()):
        n_days_empty = len(set().union(*per_store.values()))
        all_stores = len(per_store) == n_eff_city[city]
        all_days = all(v == measured_kc[(kw, city)][s] for s, v in per_store.items())
        if all_stores and all_days:
            when = (f"all {n_days} days" if n_days_empty == n_days and all(len(v) == n_days for v in per_store.values())
                    else "every measured day")
            notes.append(f"{kw}: no results in {city} on {when} — measured, not a failure.")
        else:
            where = "all stores" if all_stores else _join_names([stores[s]["name"] for s in sorted(per_store)])
            notes.append(f"{kw}: no results at {where} in {city} on {n_days_empty} day"
                         f"{'s' if n_days_empty != 1 else ''} — measured, not a failure.")
    for a in alias_rows:
        s, c = stores.get(a["store_id"], {}), stores.get(a["canonical_store_id"], {})
        notes.append(f"{a['store_id']} ({s.get('name')}) duplicates {a['canonical_store_id']} ({c.get('name')}) "
                     f"and is counted once: {a['evidence']}.")

    # --- summary sentence
    if latest is None:
        summary = "Nothing has been measured yet."
    else:
        head = (f"Latest day ({_fmt_day(latest)}) fully measured" if trusted
                else f"Latest day ({_fmt_day(latest)}) NOT fully trusted ({bad_latest} cells unmeasured or suspect, "
                     f"first-screen coverage {round(cov_latest * 100)}%)")
        bits = []
        for g in gaps:
            if g["day"] == latest and not trusted:
                continue
            city_set = sorted({stores[s]["city"] for s in g["store_ids"]})
            what = {"depth": f"positions {g.get('from_position', '')}+ missing", "unmeasured": "cells unmeasured",
                    "suspect": "suspect cells excluded"}[g["kind"]]
            bits.append(f"{_fmt_day(g['day'])} {what} at {len(g['store_ids'])} {'/'.join(city_set)} "
                        f"store{'s' if len(g['store_ids']) != 1 else ''}"
                        + (" (first screen complete)" if g["kind"] == "depth" else ""))
        for a in alias_rows:
            bits.append(f"{a['store_id']} duplicates {a['canonical_store_id']} and is counted once")
        summary = head + ("; " + "; ".join(bits) if bits else "") + "."

    return {"trusted": trusted, "summary": summary, "latest_day": latest,
            "cells": {"expected": len(cells), "effective_expected": len(eff), **counts},
            "coverage_latest": cov_latest,
            "aliases": alias_rows, "gaps": gaps, "notes": notes}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run data checks and print a coverage summary.")
    ap.add_argument("--db", default=DEFAULT_DB)
    args = ap.parse_args(argv)
    conn = connect(args.db)
    rep = run_checks(conn)
    c = rep["cells"]
    print(f"Checked {args.db}")
    print(f"  trusted: {rep['trusted']}   latest day: {rep['latest_day']}")
    print(f"  {rep['summary']}")
    print(f"  cells: {c['expected']} expected, {c['effective_expected']} on effective stores: "
          f"{c['complete']} complete, {c['first_screen_only']} first-screen only, {c['empty']} empty, "
          f"{c['unmeasured']} unmeasured, {c['suspect']} suspect")
    for a in rep["aliases"]:
        print(f"  alias: {a['store_id']} -> {a['canonical_store_id']} ({a['evidence']})")
    for g in rep["gaps"]:
        print(f"  gap [{g['kind']}] {g['text']}")
    for n in rep["notes"]:
        print(f"  note: {n}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
