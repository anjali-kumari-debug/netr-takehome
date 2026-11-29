"""Ask-box tools (CONTRACT §6). Every tool takes a read-only sqlite3 connection plus JSON args
and returns a JSON-serialisable dict. Design rules:
  - every result carries `latest_day`; share-like results carry `coverage`;
  - fractions come with a `*_pct` sibling (rounded to 1 dp) and deltas are precomputed in pp,
    so the model never does arithmetic;
  - an unmeasured value is `null` with a `note` saying so -- never 0;
  - store ids always travel with store names; aliased (duplicate) stores resolve to their canonical store.
Metric logic lives in netr.metrics; tools here are thin wrappers, except plain-SQL lookups
(serp, rank, prices, stock observations, scope, query_sql).
"""
from __future__ import annotations

import re
import sqlite3
import time
from typing import Any

from netr import checks, metrics
from netr.db import BRAND, FIRST_SCREEN

MAX_ROWS = 200
SQL_TIMEOUT_S = 2.0
SQL_WHITELIST = {"v_cells", "v_rows", "v_effective_stores", "stores", "keywords", "cell_status",
                 "store_aliases", "serp_rows", "crawl_days"}
FRACTION_KEYS = {"value", "latest", "prior7", "baseline", "now", "coverage", "coverage_latest",
                 "prior_in_stock_rate"}
MEASURED = ("complete", "first_screen_only")


class ToolError(Exception):
    """Bad arguments or unavailable data; returned to the model as an is_error tool_result."""


# ---------------------------------------------------------------- helpers

def _r1(x):
    return None if x is None else round(float(x) * 100, 1)


def add_pct(obj: Any) -> Any:
    """Recursively add `<key>_pct` next to fraction fields and round delta_pp to 1 dp (keeping raw)."""
    if isinstance(obj, list):
        return [add_pct(x) for x in obj]
    if not isinstance(obj, dict):
        return obj
    out = {}
    for k, v in obj.items():
        out[k] = add_pct(v)
        if k in FRACTION_KEYS and (v is None or isinstance(v, (int, float))) and not isinstance(v, bool):
            out[f"{k}_pct"] = _r1(v)
        if k == "delta_pp" and isinstance(v, (int, float)):
            out[k] = round(float(v), 1)
        if k == "impact" and isinstance(v, (int, float)):
            out[k] = round(float(v))
    return out


def latest_day(conn) -> str | None:
    """CONTRACT §3: max(day) with >= 1 measured cell. Never wall clock."""
    r = conn.execute("SELECT MAX(day) FROM v_cells WHERE status IN ('complete','first_screen_only')").fetchone()
    return r[0] if r else None


def _days(conn) -> list[str]:
    return [r[0] for r in conn.execute("SELECT day FROM crawl_days ORDER BY day")]


def _stores(conn) -> dict[str, dict]:
    return {r["store_id"]: {"name": r["name"], "city": r["city"]}
            for r in conn.execute("SELECT store_id, name, city FROM stores")}


def _aliases(conn) -> dict[str, str]:
    return {r[0]: r[1] for r in conn.execute("SELECT store_id, canonical_store_id FROM store_aliases")}


def resolve_store(conn, s: str | None, notes: list[str]) -> str | None:
    if not s:
        return None
    stores = _stores(conn)
    sid = next((k for k, v in stores.items() if s.strip().lower() in (k.lower(), v["name"].lower())), None)
    if sid is None:
        raise ToolError(f"unknown store {s!r}; valid: " +
                        ", ".join(f"{k} ({v['name']}, {v['city']})" for k, v in sorted(stores.items())))
    al = _aliases(conn)
    if sid in al:
        c = al[sid]
        notes.append(f"{sid} ({stores[sid]['name']}) shows the same data as {c} ({stores[c]['name']}); "
                     f"it is counted once, under {c}.")
        sid = c
    return sid


def resolve_keyword(conn, k: str | None) -> str | None:
    if not k:
        return None
    kws = [r[0] for r in conn.execute("SELECT keyword FROM keywords")]
    hit = next((x for x in kws if x.lower() == k.strip().lower()), None)
    if hit is None:
        raise ToolError(f"unknown keyword {k!r}; tracked keywords: {', '.join(sorted(kws))}")
    return hit


def resolve_city(conn, c: str | None) -> str | None:
    if not c:
        return None
    cities = [r[0] for r in conn.execute("SELECT DISTINCT city FROM stores")]
    hit = next((x for x in cities if x.lower() == c.strip().lower()), None)
    if hit is None:
        raise ToolError(f"unknown city {c!r}; cities in the data: {', '.join(sorted(cities))}")
    return hit


def resolve_day(conn, d: str | None, default_latest: bool = True) -> str | None:
    if not d or str(d).lower() in ("latest", "yesterday", "today"):
        return latest_day(conn) if (d or default_latest) else None
    days = _days(conn)
    if d not in days:
        raise ToolError(f"day {d!r} not in the crawl; days available: {days[0]}..{days[-1]} (YYYY-MM-DD)")
    return d


def resolve_brand(conn, b: str | None) -> str:
    if not b:
        return BRAND
    brands = [r[0] for r in conn.execute("SELECT DISTINCT brand FROM serp_rows WHERE brand IS NOT NULL")]
    hit = next((x for x in brands if x.lower() == b.strip().lower()), None)
    if hit is None:
        raise ToolError(f"unknown brand {b!r}; brands seen: {', '.join(sorted(brands))}")
    return hit


def _metric(m: str) -> str:
    if m not in ("organic", "sponsored"):
        raise ToolError("metric must be 'organic' or 'sponsored' (kept separate on purpose)")
    return m


def _cell_breakdown(conn, day_from=None, day_to=None, keyword=None, city=None, store_id=None) -> dict:
    q = "SELECT status, COUNT(*) n FROM v_cells WHERE 1=1"
    p: list = []
    for col, val, op in (("day", day_from, ">="), ("day", day_to, "<="), ("keyword", keyword, "="),
                         ("city", city, "="), ("store_id", store_id, "=")):
        if val:
            q += f" AND {col} {op} ?"
            p.append(val)
    return {r["status"]: r["n"] for r in conn.execute(q + " GROUP BY status", p)}


def _null_note(cells: dict) -> str:
    measured = sum(cells.get(s, 0) for s in MEASURED)
    if cells.get("empty") and not measured:
        return ("measured, no results: this search returned no products here, so there is no share to "
                "report (this is NOT a 0% share)")
    return "not measured"


def _week(conn, last: str | None) -> dict | None:
    if not last:
        return None
    days = [d for d in _days(conn) if d <= last]
    return {"day_from": days[-7] if len(days) >= 7 else days[0], "day_to": last}


# ---------------------------------------------------------------- tools

def list_scope(conn) -> dict:
    ld = latest_day(conn)
    stores = _stores(conn)
    al = _aliases(conn)
    days = _days(conn)
    return {
        "brand": BRAND, "platform": "QuickShelf (the only platform in this data)",
        "latest_day": ld, "yesterday": ld, "this_week": _week(conn, ld),
        "days": {"first": days[0] if days else None, "last": days[-1] if days else None, "n": len(days)},
        "cities": sorted({v["city"] for v in stores.values()}),
        "store_counts": {c: {"distinct_stores": sum(1 for k, v in stores.items() if v["city"] == c and k not in al),
                             "store_ids_listed": sum(1 for v in stores.values() if v["city"] == c)}
                         for c in sorted({v["city"] for v in stores.values()})},
        "stores": [{"store_id": k, "store_name": v["name"], "city": v["city"]}
                   for k, v in sorted(stores.items()) if k not in al],
        "duplicate_stores": [{"store_id": k, "store_name": stores[k]["name"], "same_as": c,
                              "same_as_name": stores[c]["name"]} for k, c in al.items()],
        "keywords": [{"keyword": r[0], "monthly_searches": r[1]}
                     for r in conn.execute("SELECT keyword, monthly_searches FROM keywords ORDER BY monthly_searches DESC")],
        "brands": [r[0] for r in conn.execute("SELECT DISTINCT brand FROM serp_rows WHERE brand IS NOT NULL ORDER BY brand")],
        "first_screen": f"positions 1-{FIRST_SCREEN}",
        "data_available": "daily search results per store x keyword: rank, organic vs sponsored, price, MRP, in-stock flag",
        "data_not_available": "sales, revenue, orders, conversion, other apps (Blinkit, Zepto, Instamart...), forecasts",
    }


def _filters(conn, a: dict, notes: list[str]) -> dict:
    return {"keyword": resolve_keyword(conn, a.get("keyword")), "city": resolve_city(conn, a.get("city")),
            "store_id": resolve_store(conn, a.get("store_id"), notes)}


def _label(conn, f: dict) -> dict:
    out = {k: v for k, v in f.items() if v}
    if f.get("store_id"):
        s = _stores(conn)[f["store_id"]]
        out["store_name"], out["city"] = s["name"], s["city"]
    return out


def _groups(conn, by: str | None, f: dict) -> list[dict]:
    if not by:
        return [f]
    if by == "city":
        return [{**f, "city": c} for c in sorted({v["city"] for v in _stores(conn).values()})
                if not f.get("city") or f["city"] == c]
    if by == "store":
        rows = conn.execute("SELECT store_id, city FROM v_effective_stores ORDER BY store_id").fetchall()
        return [{**f, "store_id": r[0]} for r in rows if (not f.get("city") or r[1] == f["city"])
                and (not f.get("store_id") or r[0] == f["store_id"])]
    if by == "keyword":
        return [{**f, "keyword": r[0]} for r in conn.execute("SELECT keyword FROM keywords ORDER BY monthly_searches DESC")
                if not f.get("keyword") or r[0] == f["keyword"]]
    raise ToolError("by must be one of city, store, keyword")


def get_share(conn, metric, day_from=None, day_to=None, keyword=None, city=None, store_id=None, brand=None, by=None) -> dict:
    notes: list[str] = []
    m = _metric(metric)
    b = resolve_brand(conn, brand)
    f = _filters(conn, {"keyword": keyword, "city": city, "store_id": store_id}, notes)
    ld = latest_day(conn)
    df = resolve_day(conn, day_from) if day_from else None
    dt = resolve_day(conn, day_to) if day_to else None
    if not df and not dt:
        df = dt = ld
        notes.append(f"no days given: showing the latest day {ld}")
    groups = []
    for g in _groups(conn, by, f):
        r = metrics.share(conn, m, brand=b, day_from=df, day_to=dt, **g)
        cells = _cell_breakdown(conn, df, dt, **g)
        item = {**_label(conn, g), **r, "cells": cells}
        if r.get("value") is None:
            item["note"] = _null_note(cells)
        groups.append(item)
    out = {"metric": m, "brand": b, "day_from": df, "day_to": dt, "latest_day": ld, "notes": notes,
           "definition": f"{m} share of first-screen (positions 1-{FIRST_SCREEN}) {m} slots, weighted by monthly searches"}
    if by:
        out["by"], out["groups"] = by, groups
    else:
        out.update(groups[0])
    return add_pct(out)


def get_trend(conn, metric, keyword=None, city=None, store_id=None, brand=None, by=None) -> dict:
    notes: list[str] = []
    m = _metric(metric)
    b = resolve_brand(conn, brand)
    f = _filters(conn, {"keyword": keyword, "city": city, "store_id": store_id}, notes)
    ld = latest_day(conn)
    groups = []
    for g in _groups(conn, by, f):
        r = metrics.trend(conn, m, brand=b, **g)
        item = {**_label(conn, g), **r}
        if r.get("latest") is None:
            item["note"] = _null_note(_cell_breakdown(conn, ld, ld, **g))
        groups.append(item)
    out = {"metric": m, "brand": b, "latest_day": ld, "notes": notes,
           "definition": "latest = share on latest_day; prior7 = mean of the 7 days before; delta_pp = latest - prior7"}
    if by:
        out["by"], out["groups"] = by, groups
    else:
        out.update(groups[0])
    return add_pct(out)


def get_series(conn, metric, keyword=None, city=None, store_id=None, brand=None) -> dict:
    notes: list[str] = []
    m = _metric(metric)
    b = resolve_brand(conn, brand)
    f = _filters(conn, {"keyword": keyword, "city": city, "store_id": store_id}, notes)
    ser = metrics.daily_series(conn, m, brand=b, **f)
    for p in ser:
        if p.get("value") is None:
            p["note"] = _null_note(_cell_breakdown(conn, p["day"], p["day"], **f))
    return add_pct({"metric": m, "brand": b, **_label(conn, f), "latest_day": latest_day(conn),
                    "notes": notes, "series": ser})


def get_losses(conn, city=None) -> dict:
    c = resolve_city(conn, city)
    return add_pct({"brand": BRAND, "city": c, "latest_day": latest_day(conn),
                    "definition": "sustained organic first-screen share drops (change point), largest search impact first",
                    "losses": metrics.losses(conn, city=c)})


def get_competitor_shifts(conn, city=None) -> dict:
    c = resolve_city(conn, city)
    return add_pct({"city": c, "latest_day": latest_day(conn),
                    "definition": "sustained competitor share gains; since = first day of the new level",
                    "shifts": metrics.competitor_shifts(conn, city=c)})


def get_stock_alerts(conn) -> dict:
    return add_pct({"brand": BRAND, "latest_day": latest_day(conn),
                    "definition": "our SKUs out of stock on the latest >=3 consecutive days at a store where they were usually in stock",
                    "alerts": metrics.stock_alerts(conn)})


def _stock_history(out_rows, ld, b, sid, product_id, summary, notes, broad) -> dict:
    """day='all': compress each (product, store) history into runs of the same status, so
    'since when' is read directly (the last run's `from`) and the result stays small."""
    pairs: dict = {}
    for x in out_rows:  # out_rows are ordered by day
        key = (x["product_id"], x["store_id"])
        e = pairs.setdefault(key, {k: x[k] for k in ("product_id", "title", "brand", "store_id", "store_name", "city")}
                             | {"runs": []})
        runs = e["runs"]
        if runs and runs[-1]["status"] == x["status"]:
            runs[-1]["to"] = x["day"]
            runs[-1]["days_observed"] += 1
        else:
            runs.append({"status": x["status"], "from": x["day"], "to": x["day"], "days_observed": 1})
    items = list(pairs.values())
    for e in items:
        e["status_on_latest_day"] = e["runs"][-1]["status"] if e["runs"][-1]["to"] == ld else "unknown"
        e["current_status_since"] = e["runs"][-1]["from"] if e["runs"][-1]["to"] == ld else None
    if broad:
        items = [e for e in items if any(r["status"] == "oos" for r in e["runs"])]
        notes.append("broad query: only product x store pairs with any out-of-stock day are listed")
    items.sort(key=lambda e: (e["status_on_latest_day"] != "oos", e["store_id"], e["product_id"]))
    notes.append("runs: consecutive observed days with the same status; days the product was not seen are skipped")
    return {"latest_day": ld, "day": "all", "brand": b, "store_id": sid, "product_id": product_id,
            "summary_product_store_days": summary, "items": items[:MAX_ROWS], "truncated": len(items) > MAX_ROWS,
            "notes": notes}


def get_stock(conn, store_id=None, day=None, product_id=None, brand=None) -> dict:
    """Stock consensus per (product, store, day) from trusted observations (v_rows).
    oos = every observation that day says out of stock; in_stock = any says in stock."""
    notes: list[str] = []
    sid = resolve_store(conn, store_id, notes)
    ld = latest_day(conn)
    all_days = str(day or "").lower() == "all"
    d = None if all_days else resolve_day(conn, day)
    b = None if product_id and not brand else resolve_brand(conn, brand)
    q = ("SELECT product_id, MAX(title) title, MAX(brand) brand, store_id, MAX(store_name) store_name, MAX(city) city, day,"
         " COUNT(*) n_obs, SUM(in_stock) n_in_stock, GROUP_CONCAT(DISTINCT keyword) kws FROM v_rows WHERE 1=1")
    p: list = []
    for col, val in (("store_id", sid), ("day", d), ("product_id", product_id), ("brand", b)):
        if val:
            q += f" AND {col} = ?"
            p.append(val)
    q += " GROUP BY product_id, store_id, day ORDER BY day, store_id, product_id"
    rows = conn.execute(q, p).fetchall()
    out_rows = [{"product_id": r["product_id"], "title": r["title"], "brand": r["brand"], "store_id": r["store_id"],
                 "store_name": r["store_name"], "city": r["city"], "day": r["day"],
                 "status": "in_stock" if r["n_in_stock"] else "oos", "observations": r["n_obs"],
                 "keywords": sorted(r["kws"].split(","))} for r in rows]
    summary = {"in_stock": sum(1 for x in out_rows if x["status"] == "in_stock"),
               "oos": sum(1 for x in out_rows if x["status"] == "oos")}
    if all_days:
        return _stock_history(out_rows, ld, b, sid, product_id, summary, notes, broad=not product_id and not sid)
    oos_first = sorted(out_rows, key=lambda x: x["status"] != "oos")
    if not product_id and not sid:  # broad query: list only problems, keep the counts
        oos_first = [x for x in oos_first if x["status"] == "oos"]
        notes.append("broad query: only out-of-stock rows are listed; summary counts every product x store")
    truncated = len(oos_first) > MAX_ROWS
    if not out_rows:
        notes.append("no observations: the product was not seen in any trusted result for this filter (status unknown, not out of stock)")
    notes.append("products not seen in a store's results that day are 'unknown' and not listed")
    return {"latest_day": ld, "day": "all" if all_days else d, "brand": b, "store_id": sid, "product_id": product_id,
            "summary": summary, "rows": oos_first[:MAX_ROWS], "truncated": truncated, "notes": notes}


def _cell(conn, sid, kw, d):
    return conn.execute("SELECT * FROM cell_status WHERE store_id=? AND keyword=? AND day=?", (sid, kw, d)).fetchone()


def _depth_note(cell) -> str | None:
    if cell is None or cell["status"] in ("unmeasured", "suspect"):
        return "not measured: this search was not captured reliably for this store and day"
    if cell["status"] == "empty":
        return "measured, no results: the search returned no products"
    if cell["status"] == "first_screen_only" and (cell["total"] or 0) > cell["measured_max_position"]:
        return (f"positions {cell['measured_max_position'] + 1}-{cell['total']} were not measured "
                f"(only the first screen was captured); do not treat them as absent")
    return None


def get_serp(conn, store_id, keyword, day=None) -> dict:
    notes: list[str] = []
    sid = resolve_store(conn, store_id, notes)
    kw = resolve_keyword(conn, keyword)
    d = resolve_day(conn, day)
    cell = _cell(conn, sid, kw, d)
    rows = conn.execute("SELECT position, product_id, title, brand, price, mrp, in_stock, sponsored FROM v_rows"
                        " WHERE store_id=? AND keyword=? AND day=? ORDER BY position", (sid, kw, d)).fetchall()
    st = _stores(conn)[sid]
    dn = _depth_note(cell)
    if dn:
        notes.append(dn)
    return {"store_id": sid, "store_name": st["name"], "city": st["city"], "keyword": kw, "day": d,
            "latest_day": latest_day(conn),
            "cell": None if cell is None else {k: cell[k] for k in ("status", "total", "measured_max_position", "reason")},
            "rows": [{**dict(r), "in_stock": bool(r["in_stock"]), "sponsored": bool(r["sponsored"]),
                      "first_screen": r["position"] <= FIRST_SCREEN} for r in rows],
            "notes": notes}


def get_product_rank(conn, keyword, product_id=None, brand=None, store_id=None, city=None, day=None) -> dict:
    notes: list[str] = []
    if not product_id and not brand:
        brand = BRAND
    b = resolve_brand(conn, brand) if brand else None
    kw = resolve_keyword(conn, keyword)
    sid = resolve_store(conn, store_id, notes)
    c = resolve_city(conn, city)
    d = resolve_day(conn, day)
    stores = conn.execute("SELECT store_id, name, city FROM v_effective_stores ORDER BY store_id").fetchall()
    out = []
    for s in stores:
        if (sid and s["store_id"] != sid) or (c and s["city"] != c):
            continue
        cell = _cell(conn, s["store_id"], kw, d)
        q = ("SELECT position, product_id, title, brand, sponsored, in_stock, price FROM v_rows"
             " WHERE store_id=? AND keyword=? AND day=?")
        p = [s["store_id"], kw, d]
        if product_id:
            q += " AND product_id=?"
            p.append(product_id)
        if b:
            q += " AND brand=?"
            p.append(b)
        hits = [dict(r) for r in conn.execute(q + " ORDER BY position", p)]
        org = [h for h in hits if not h["sponsored"]]
        spon = [h for h in hits if h["sponsored"]]
        item = {"store_id": s["store_id"], "store_name": s["name"], "city": s["city"],
                "cell_status": cell["status"] if cell else "unmeasured",
                "measured_to_position": cell["measured_max_position"] if cell else 0,
                "best_organic_position": org[0]["position"] if org else None,
                "best_sponsored_position": spon[0]["position"] if spon else None,
                "listings": [{**h, "sponsored": bool(h["sponsored"]), "in_stock": bool(h["in_stock"])} for h in hits]}
        if not org:
            if cell is None or cell["status"] in ("unmeasured", "suspect", "empty"):
                item["note"] = _depth_note(cell)
            elif cell["status"] == "first_screen_only":
                item["note"] = (f"not found organically in measured positions 1-{cell['measured_max_position']}; "
                                f"positions {cell['measured_max_position'] + 1}-{cell['total']} not measured, so the rank is unknown")
            else:
                item["note"] = f"not listed organically (all {cell['total']} positions checked)"
        out.append(item)
    return {"keyword": kw, "day": d, "product_id": product_id, "brand": b, "latest_day": latest_day(conn),
            "stores": out, "notes": notes}


def get_prices(conn, brand=None, keyword=None, city=None, day=None) -> dict:
    b = resolve_brand(conn, brand) if brand else None
    kw = resolve_keyword(conn, keyword)
    c = resolve_city(conn, city)
    d = resolve_day(conn, day)
    q = ("SELECT brand, keyword, city, COUNT(*) n, MIN(price) lo, MAX(price) hi, AVG(price) avg_p,"
         " AVG(1.0 - price/mrp) avg_disc, MAX(1.0 - price/mrp) max_disc, SUM(price < mrp) n_disc"
         " FROM v_rows WHERE day=? AND price IS NOT NULL AND mrp > 0")
    p: list = [d]
    for col, val in (("brand", b), ("keyword", kw), ("city", c)):
        if val:
            q += f" AND {col}=?"
            p.append(val)
    rows = conn.execute(q + " GROUP BY brand, keyword, city ORDER BY keyword, city, brand", p).fetchall()
    out = [{"brand": r["brand"], "keyword": r["keyword"], "city": r["city"], "listings": r["n"],
            "lowest_price": r["lo"], "highest_price": r["hi"], "avg_price": round(r["avg_p"], 1),
            "avg_discount_pct": _r1(r["avg_disc"]), "max_discount_pct": _r1(r["max_disc"]),
            "discounted_listings": r["n_disc"]} for r in rows]
    return {"day": d, "latest_day": latest_day(conn), "brand": b, "keyword": kw, "city": c,
            "definition": "prices in INR across trusted listings at effective stores; discount = 1 - price/MRP",
            "rows": out[:MAX_ROWS], "truncated": len(out) > MAX_ROWS,
            "notes": [] if out else ["no listings for this filter on this day"]}


def get_coverage(conn) -> dict:
    out: dict = {"latest_day": latest_day(conn)}
    try:
        out["report"] = checks.coverage_report(conn)
    except NotImplementedError:
        out["report"] = None
    rows = conn.execute("SELECT day, status, COUNT(*) n, GROUP_CONCAT(DISTINCT store_id) stores FROM v_cells"
                        " WHERE status != 'complete' GROUP BY day, status ORDER BY day").fetchall()
    out["non_complete_cells"] = [{"day": r["day"], "status": r["status"], "cells": r["n"],
                                  "store_ids": sorted(r["stores"].split(","))} for r in rows]
    out["meaning"] = {"first_screen_only": "positions 1-8 trusted, deeper positions not measured",
                      "empty": "measured, search returned no products", "unmeasured": "not captured",
                      "suspect": "captured but failed consistency checks; excluded"}
    return out


# ---------------------------------------------------------------- query_sql

_ALLOWED_ACTIONS = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION, getattr(sqlite3, "SQLITE_RECURSIVE", 33)}
_DENY_FUNCS = {"load_extension", "readfile", "writefile", "edit", "fts3_tokenizer"}


def _make_authorizer(real_names: set[str]):
    """Allow SELECT, FUNCTION (minus a denylist), RECURSIVE, and READ of whitelisted tables/views.
    A READ naming something that is not a real schema object is a CTE (its rows can only come from
    other, separately authorised reads), so it is allowed; real non-whitelisted objects and every
    sqlite_* internal table are denied."""
    def auth(action, arg1, arg2, dbname, source):
        if action == sqlite3.SQLITE_READ:
            name = (arg1 or "").lower()
            if dbname not in ("main", None) or name.startswith("sqlite_"):
                return sqlite3.SQLITE_DENY
            if name in SQL_WHITELIST or name not in real_names:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            return sqlite3.SQLITE_DENY if (arg2 or "").lower() in _DENY_FUNCS else sqlite3.SQLITE_OK
        return sqlite3.SQLITE_OK if action in _ALLOWED_ACTIONS else sqlite3.SQLITE_DENY
    return auth


def _strip_comments(sql: str) -> str:
    return re.sub(r"--[^\n]*|/\*.*?\*/", " ", sql, flags=re.S).strip()


def query_sql(conn, sql: str) -> dict:
    """Read-only SELECT over whitelisted views/tables. Enforced by a dedicated mode=ro connection,
    an authorizer (SELECT/READ-on-whitelist/FUNCTION only), a 2 s progress-handler deadline and a row cap."""
    body = _strip_comments(sql or "")
    if not re.match(r"(?is)^(select|with)\b", body):
        raise ToolError("only a single SELECT (or WITH ... SELECT) statement is allowed")
    path = next((r[2] for r in conn.execute("PRAGMA database_list") if r[1] == "main"), "")
    own = bool(path)
    qc = sqlite3.connect(f"file:{path}?mode=ro", uri=True) if own else conn
    deadline = time.monotonic() + SQL_TIMEOUT_S
    try:
        qc.execute("PRAGMA query_only=ON")
        real = {r[0].lower() for r in qc.execute("SELECT name FROM sqlite_master")}
        qc.set_authorizer(_make_authorizer(real))
        qc.set_progress_handler(lambda: 1 if time.monotonic() > deadline else 0, 1000)
        try:
            cur = qc.execute(sql)
            cols = [c[0] for c in cur.description or []]
            rows = cur.fetchmany(MAX_ROWS + 1)
        except sqlite3.DatabaseError as e:
            msg = str(e)
            if "interrupted" in msg:
                msg = f"query exceeded {SQL_TIMEOUT_S:.0f}s and was stopped"
            elif "not authorized" in msg or "prohibited" in msg:
                msg = ("not authorized: only SELECT on " + ", ".join(sorted(SQL_WHITELIST)) + " is allowed")
            raise ToolError(msg) from None
        except sqlite3.ProgrammingError as e:
            raise ToolError(str(e)) from None
    finally:
        qc.set_authorizer(None)
        qc.set_progress_handler(None, 0)
        if own:
            qc.close()
    return {"columns": cols, "rows": [list(r) for r in rows[:MAX_ROWS]], "truncated": len(rows) > MAX_ROWS,
            "latest_day": latest_day(conn),
            "notes": ["v_rows/v_cells already exclude duplicate stores and untrusted depth; prefer them"]}


# ---------------------------------------------------------------- registry + schemas

_S = {"type": "string"}
_METRIC = {"type": "string", "enum": ["organic", "sponsored"],
           "description": "organic (earned) or sponsored (paid ads); always separate"}
_FILT = {"keyword": {**_S, "description": "tracked keyword, e.g. 'protein bar'"},
         "city": {**_S, "description": "city name"},
         "store_id": {**_S, "description": "store id (S01) or store name"},
         "brand": {**_S, "description": f"brand; default {BRAND}"}}
_DAY = {**_S, "description": "YYYY-MM-DD or 'latest' (default latest day)"}
_BY = {"type": "string", "enum": ["city", "store", "keyword"], "description": "optional breakdown"}


def _schema(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": False}


TOOLS: dict[str, dict] = {
    "list_scope": {"fn": list_scope, "description":
                   "What data exists: brand, latest day (= 'yesterday'), 'this week' day range, cities, stores (with names), "
                   "duplicate stores, keywords with monthly searches, brands, and what is NOT in the data. Call first.",
                   "schema": _schema({})},
    "get_share": {"fn": get_share, "description":
                  "Search-weighted first-screen share (organic OR sponsored) for a brand over a day range and optional "
                  "keyword/city/store; defaults to the latest day. Optional 'by' breakdown. value is null when not measured.",
                  "schema": _schema({"metric": _METRIC, "day_from": _DAY, "day_to": _DAY, **_FILT, "by": _BY}, ["metric"])},
    "get_trend": {"fn": get_trend, "description":
                  "Latest-day share vs mean of the prior 7 days, with delta_pp precomputed. Optional 'by' breakdown "
                  "(city/store/keyword) to find where ground was lost.",
                  "schema": _schema({"metric": _METRIC, **_FILT, "by": _BY}, ["metric"])},
    "get_series": {"fn": get_series, "description": "Daily share series (one value per day) for a brand and filter.",
                   "schema": _schema({"metric": _METRIC, **_FILT}, ["metric"])},
    "get_losses": {"fn": get_losses, "description":
                   f"Where {BRAND} lost organic ground (keyword x city), since when, impact in monthly searches, per-store "
                   "drill-down and causes (competitor / ads / stock).",
                   "schema": _schema({"city": _FILT["city"]})},
    "get_competitor_shifts": {"fn": get_competitor_shifts, "description":
                              "Competitors that gained organic or sponsored share, with since-date, baseline, now, delta_pp.",
                              "schema": _schema({"city": _FILT["city"]})},
    "get_stock_alerts": {"fn": get_stock_alerts, "description":
                         f"{BRAND} products out of stock that normally are in stock (store, since when, days).",
                         "schema": _schema({})},
    "get_stock": {"fn": get_stock, "description":
                  "Stock status per product x store x day from observed listings (oos first). day: YYYY-MM-DD, 'latest' "
                  "(default) or 'all' (history). Defaults to our brand unless product_id is given.",
                  "schema": _schema({"store_id": _FILT["store_id"], "day": {**_S, "description": "YYYY-MM-DD, latest, or all"},
                                     "product_id": {**_S, "description": "e.g. P001"}, "brand": _FILT["brand"]})},
    "get_serp": {"fn": get_serp, "description":
                 "The trusted result list for one store x keyword x day (position, brand, sponsored, price, stock) and "
                 "how deep it was measured.",
                 "schema": _schema({"store_id": _FILT["store_id"], "keyword": _FILT["keyword"], "day": _DAY},
                                   ["store_id", "keyword"])},
    "get_product_rank": {"fn": get_product_rank, "description":
                         "Where a product or brand ranks for a keyword per store on a day (organic and sponsored "
                         "separately); says 'not measured' where depth was not captured.",
                         "schema": _schema({"keyword": _FILT["keyword"], "product_id": {**_S}, "brand": _FILT["brand"],
                                            "store_id": _FILT["store_id"], "city": _FILT["city"], "day": _DAY}, ["keyword"])},
    "get_prices": {"fn": get_prices, "description":
                   "Price and discount summary per brand x keyword x city on a day (lowest/highest/avg price in INR, "
                   "avg/max discount vs MRP). Omit brand to compare brands.",
                   "schema": _schema({"brand": _FILT["brand"], "keyword": _FILT["keyword"], "city": _FILT["city"], "day": _DAY})},
    "get_coverage": {"fn": get_coverage, "description":
                     "Data quality: which cells were not fully measured (e.g. depth gaps), duplicate stores, trust.",
                     "schema": _schema({})},
    "query_sql": {"fn": query_sql, "description":
                  "Last resort: one read-only SELECT over v_rows, v_cells, v_effective_stores, stores, keywords, "
                  "cell_status, store_aliases, serp_rows, crawl_days. Max 200 rows, 2 s. Prefer v_rows/v_cells.",
                  "schema": _schema({"sql": _S}, ["sql"])},
}


def tool_specs() -> list[dict]:
    """Provider-neutral specs: [{"name","description","input_schema"}]."""
    return [{"name": n, "description": t["description"], "input_schema": t["schema"]} for n, t in TOOLS.items()]


def run_tool(conn, name: str, args: dict | None) -> tuple[dict, bool]:
    """Execute a tool. Returns (result, is_error). Never raises for tool-level problems."""
    t = TOOLS.get(name)
    if t is None:
        return {"error": f"unknown tool {name!r}; available: {', '.join(TOOLS)}"}, True
    args = dict(args or {})
    allowed = set(t["schema"]["properties"])
    extra = set(args) - allowed
    if extra:
        return {"error": f"unexpected arguments {sorted(extra)}; allowed: {sorted(allowed)}"}, True
    missing = [k for k in t["schema"]["required"] if not args.get(k)]
    if missing:
        return {"error": f"missing required arguments {missing}"}, True
    try:
        return t["fn"](conn, **args), False
    except ToolError as e:
        return {"error": str(e)}, True
    except NotImplementedError:
        return {"error": f"{name} is not available yet (metrics module not implemented)"}, True
    except Exception as e:  # noqa: BLE001 - surface to the model, don't crash the request
        return {"error": f"{name} failed: {type(e).__name__}: {e}"}, True

