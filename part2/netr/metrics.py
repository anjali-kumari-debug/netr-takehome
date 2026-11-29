"""Metrics (CONTRACT §3–4). Public signatures are frozen; private helpers and `_`-prefixed kwargs are not.

Everything reads only the trusted views (`v_cells`, `v_rows`, `v_effective_stores`) plus `keywords` and
`crawl_days`. One bulk load per call (`_Data`), aggregation in Python. `None` means "not measured" and is
never turned into 0; a brand that is absent from a measured cell whose pool is non-empty scores 0 there.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import date
from statistics import mean

from netr.db import BRAND, FIRST_SCREEN

MEASURED = ("complete", "first_screen_only")
T_BY_METRIC = {"organic": 0.10, "sponsored": 0.20}
MIN_BEFORE, MIN_AFTER = 3, 3
OOS_DAYS = 3
MIN_EARLIER_KNOWN = 3
MIN_PRIOR_IN_STOCK = 0.8
LOSS_MIN_PP = -5.0
ADS_DROP_PP = 10.0
ALL_SLOTS_SHARE = 0.95
METRICS = ("organic", "sponsored")


def _check_metric(metric):
    if metric not in METRICS:
        raise ValueError(f"metric must be one of {METRICS}, got {metric!r}")


# ----------------------------------------------------------------------------- data loading
def latest_day(conn):
    r = conn.execute("SELECT max(day) FROM v_cells WHERE status IN ('complete','first_screen_only')").fetchone()
    return r[0] if r and r[0] is not None else None


class _Data:
    """Cells, per-cell first-screen counts and (optionally) all trusted rows for one filter, loaded once."""

    def __init__(self, conn, keyword=None, city=None, store_id=None, day_from=None, day_to=None, rows=False):
        self.latest = latest_day(conn)
        self.stores = {r["store_id"]: {"name": r["name"], "city": r["city"]}
                       for r in conn.execute("SELECT store_id, name, city FROM v_effective_stores")}
        self.n_city = defaultdict(int)
        for s in self.stores.values():
            self.n_city[s["city"]] += 1
        self.cities = sorted(self.n_city)
        self.vols = {r[0]: r[1] for r in conn.execute("SELECT keyword, monthly_searches FROM keywords")}
        days = {r[0] for r in conn.execute("SELECT day FROM crawl_days")}
        days |= {r[0] for r in conn.execute("SELECT DISTINCT day FROM cell_status")}
        if self.latest is not None:
            days = {d for d in days if d <= self.latest}
        if day_from:
            days = {d for d in days if d >= day_from}
        if day_to:
            days = {d for d in days if d <= day_to}
        self.days = sorted(days)

        where, args = [], []
        for col, val in (("keyword", keyword), ("city", city), ("store_id", store_id)):
            if val is not None:
                where.append(f"{col} = ?")
                args.append(val)
        if day_from:
            where.append("day >= ?")
            args.append(day_from)
        if day_to:
            where.append("day <= ?")
            args.append(day_to)
        if self.latest is not None:
            where.append("day <= ?")
            args.append(self.latest)
        w = (" WHERE " + " AND ".join(where)) if where else ""
        self.cells = []
        for r in conn.execute(f"SELECT store_id, keyword, day, status, city, monthly_searches FROM v_cells{w}", args):
            self.cells.append({"store_id": r[0], "keyword": r[1], "day": r[2], "status": r[3], "city": r[4],
                               "w": r[5] / self.n_city[r[4]] if self.n_city[r[4]] else 0.0})
        # per-cell first-screen counts: key -> {"organic": [total, {brand: n}], "sponsored": [...]}
        self.counts = {}
        self.rows = [] if rows else None
        cols = "store_id, keyword, day, position, brand, sponsored"
        if rows:
            cols += ", product_id, title, in_stock, city, store_name"
        q = f"SELECT {cols} FROM v_rows{w}"
        if not rows:
            q += (" AND " if w else " WHERE ") + f"position <= {int(FIRST_SCREEN)}"
        names = [c.strip() for c in cols.split(",")]
        for r in conn.execute(q, args):
            if rows:
                r = dict(zip(names, r))
                self.rows.append(r)
                r = (r["store_id"], r["keyword"], r["day"], r["position"], r["brand"], r["sponsored"])
            if r[3] > FIRST_SCREEN:
                continue
            key = (r[0], r[1], r[2])
            c = self.counts.get(key)
            if c is None:
                c = self.counts[key] = {"organic": [0, defaultdict(int)], "sponsored": [0, defaultdict(int)]}
            m = c["sponsored" if r[5] else "organic"]
            m[0] += 1
            m[1][r[4]] += 1
        self.brands = sorted({b for c in self.counts.values() for m in c.values() for b in m[1]})

    def x(self, cell, metric, brand):
        """Cell share for brand, or None if undefined (not measured, or no rows of that kind on the first screen)."""
        if cell["status"] not in MEASURED:
            return None
        c = self.counts.get((cell["store_id"], cell["keyword"], cell["day"]))
        if c is None:
            return None
        tot, by_brand = c[metric]
        return by_brand.get(brand, 0) / tot if tot else None


def _select(cells, keyword=None, city=None, store_id=None, day=None):
    return [c for c in cells if (keyword is None or c["keyword"] == keyword) and (city is None or c["city"] == city)
            and (store_id is None or c["store_id"] == store_id) and (day is None or c["day"] == day)]


def _aggregate(d: _Data, cells, metric, brand):
    num = den = exp_w = cov_w = 0.0
    n = 0
    for c in cells:
        exp_w += c["w"]
        if c["status"] in ("complete", "first_screen_only", "empty"):
            cov_w += c["w"]
        x = d.x(c, metric, brand)
        if x is None:
            continue
        num += c["w"] * x
        den += c["w"]
        n += 1
    return (num / den if den else None), (cov_w / exp_w if exp_w else 0.0), n


def _series(d: _Data, cells, metric, brand):
    by_day = defaultdict(list)
    for c in cells:
        by_day[c["day"]].append(c)
    out = []
    for day in d.days:
        v, cov, _ = _aggregate(d, by_day.get(day, []), metric, brand)
        out.append({"day": day, "value": v, "coverage": cov})
    return out


def _trend_from_series(ser, latest):
    idx = next((i for i, p in enumerate(ser) if p["day"] == latest), None)
    if idx is None:
        return {"latest_day": latest, "latest": None, "prior7": None, "delta_pp": None, "coverage_latest": 0.0}
    cur = ser[idx]
    prior = [p["value"] for p in ser[max(0, idx - 7):idx] if p["value"] is not None]
    prior7 = mean(prior) if prior else None
    delta = None if cur["value"] is None or prior7 is None else (cur["value"] - prior7) * 100
    return {"latest_day": latest, "latest": cur["value"], "prior7": prior7, "delta_pp": delta,
            "coverage_latest": cur["coverage"]}


# ----------------------------------------------------------------------------- public: shares
def share(conn, metric, brand=None, day_from=None, day_to=None, keyword=None, city=None, store_id=None):
    _check_metric(metric)
    brand = brand or BRAND
    d = _Data(conn, keyword=keyword, city=city, store_id=store_id, day_from=day_from, day_to=day_to)
    v, cov, n = _aggregate(d, d.cells, metric, brand)
    return {"value": v, "coverage": cov, "n_cells": n,
            "day_from": day_from or (d.days[0] if d.days else None),
            "day_to": day_to or (d.days[-1] if d.days else None)}


def daily_series(conn, metric, brand=None, keyword=None, city=None, store_id=None):
    _check_metric(metric)
    d = _Data(conn, keyword=keyword, city=city, store_id=store_id)
    return _series(d, d.cells, metric, brand or BRAND)


def trend(conn, metric, brand=None, keyword=None, city=None, store_id=None):
    _check_metric(metric)
    d = _Data(conn, keyword=keyword, city=city, store_id=store_id)
    return _trend_from_series(_series(d, d.cells, metric, brand or BRAND), d.latest)


def _change_point_full(series, threshold=0.10, min_before=MIN_BEFORE, min_after=MIN_AFTER):
    """-> (day, baseline, now) or None. series: [{"day","value"}]; None values are skipped."""
    pts = [(p["day"], p["value"]) for p in series if p.get("value") is not None]
    for i in range(min_before, len(pts) - min_after + 1):
        base = mean(v for _, v in pts[:i])
        diffs = [v - base for _, v in pts[i:]]
        if all(x > threshold for x in diffs) or all(x < -threshold for x in diffs):
            return pts[i][0], base, mean(v for _, v in pts[i:])
    return None


def change_point(series, threshold=0.10, min_before=3, min_after=3):
    cp = _change_point_full(series, threshold, min_before, min_after)
    return cp[0] if cp else None


# ----------------------------------------------------------------------------- competitors
def _competitor_shifts(d: _Data, city=None, own=None):
    own = own or BRAND
    groups = defaultdict(list)
    for c in d.cells:
        if city is None or c["city"] == city:
            groups[(c["keyword"], c["city"])].append(c)
    out = []
    for (kw, cty), cells in groups.items():
        present = {b for c in cells for m in d.counts.get((c["store_id"], c["keyword"], c["day"]), {}).values()
                   for b in m[1]}
        for b in sorted(present - {own}):
            for metric in METRICS:
                cp = _change_point_full(_series(d, cells, metric, b), threshold=T_BY_METRIC[metric])
                if cp and cp[2] > cp[1]:
                    out.append({"brand": b, "keyword": kw, "city": cty, "metric": metric, "baseline": cp[1],
                                "now": cp[2], "delta_pp": (cp[2] - cp[1]) * 100, "since": cp[0]})
    out.sort(key=lambda s: (-(s["delta_pp"] / 100) * d.vols.get(s["keyword"], 0), s["brand"], s["keyword"],
                            s["city"], s["metric"]))
    return out


def competitor_shifts(conn, city=None):
    return _competitor_shifts(_Data(conn, city=city), city)


# ----------------------------------------------------------------------------- stock
def _consensus(d: _Data, brand):
    """-> ({(pid, store, day): 'oos'|'in_stock'}, products {pid: title}, keywords {(pid, store): set})."""
    obs = defaultdict(list)
    titles, kws, kws_city = {}, defaultdict(set), defaultdict(set)
    for r in d.rows:
        if r["brand"] != brand:
            continue
        pid = r["product_id"]
        obs[(pid, r["store_id"], r["day"])].append(r["in_stock"])
        titles.setdefault(pid, r["title"])
        kws[(pid, r["store_id"])].add(r["keyword"])
        kws_city[(pid, r["city"])].add(r["keyword"])
    cons = {k: ("in_stock" if any(v) else "oos") for k, v in obs.items()}
    return cons, titles, kws, kws_city


def stock_status(conn, brand=None, store_id=None, day=None):
    brand = brand or BRAND
    d = _Data(conn, store_id=store_id, rows=True)
    cons, titles, _, _ = _consensus(d, brand)
    stores = [s for s in sorted(d.stores) if store_id is None or s == store_id]
    days = [x for x in d.days if day is None or x == day]
    out = []
    for pid in sorted(titles):
        for s in stores:
            for x in days:
                out.append({"product_id": pid, "title": titles[pid], "store_id": s, "store_name": d.stores[s]["name"],
                            "city": d.stores[s]["city"], "day": x, "status": cons.get((pid, s, x), "unknown")})
    return out


def _stock_alerts(d: _Data, brand=None, city=None):
    brand = brand or BRAND
    cons, titles, kws, _ = _consensus(d, brand)
    out = []
    if d.latest is None:
        return out
    for s in sorted(d.stores):
        if city is not None and d.stores[s]["city"] != city:
            continue
        for pid in sorted(titles):
            known = [(x, cons[(pid, s, x)]) for x in d.days if (pid, s, x) in cons]
            if not known or known[-1][0] != d.latest:
                continue
            tail = 0
            for _, st in reversed(known):
                if st != "oos":
                    break
                tail += 1
            if tail < OOS_DAYS:
                continue
            earlier = known[:-tail]
            if len(earlier) < MIN_EARLIER_KNOWN:
                continue
            rate = sum(st == "in_stock" for _, st in earlier) / len(earlier)
            if rate < MIN_PRIOR_IN_STOCK:
                continue
            out.append({"product_id": pid, "title": titles[pid], "store_id": s, "store_name": d.stores[s]["name"],
                        "city": d.stores[s]["city"], "oos_since": known[-tail][0], "days_oos": tail,
                        "prior_in_stock_rate": rate, "keywords": sorted(kws[(pid, s)])})
    return out


def stock_alerts(conn, brand=None):
    return _stock_alerts(_Data(conn, rows=True), brand)


# ----------------------------------------------------------------------------- losses
def _pct(v):
    return "n/a" if v is None else f"{round(v * 100)}%"


def _pp(v):
    if v is None:
        return "n/a"
    r = round(v)
    return f"{'+' if r > 0 else '−' if r < 0 else ''}{abs(r)}pp"


def _fmt_day(x):
    try:
        return (lambda _d: f"{_d:%b} {_d.day}")(date.fromisoformat(x))
    except (TypeError, ValueError):
        return str(x)


def _names(names):
    names = list(names)
    return " and ".join(names) if len(names) <= 2 else ", ".join(names[:-1]) + " and " + names[-1]


def _ad_slots(d: _Data, cells):
    """Typical number of sponsored slots on a first screen in these cells (mode), for wording."""
    hist = defaultdict(int)
    for c in cells:
        cnt = d.counts.get((c["store_id"], c["keyword"], c["day"]))
        if cnt and cnt["sponsored"][0]:
            hist[cnt["sponsored"][0]] += 1
    return max(hist, key=lambda k: (hist[k], k)) if hist else None


def _competitor_cause(d, brand, shifts, cells):
    shifts = sorted(shifts, key=lambda s: s["metric"] != "sponsored")
    since = min(s["since"] for s in shifts)
    parts = []
    for s in shifts:
        if s["metric"] == "sponsored":
            if s["now"] >= ALL_SLOTS_SHARE:
                n = _ad_slots(d, cells)
                slots = "both ad slots" if n == 2 else "every ad slot" if n is None else f"all {n} ad slots"
                parts.append(f"took {slots} (sponsored share {_pct(s['baseline'])} → {_pct(s['now'])})")
            else:
                parts.append(f"raised its sponsored share {_pct(s['baseline'])} → {_pct(s['now'])}")
        else:
            parts.append(f"gained organic share {_pct(s['baseline'])} → {_pct(s['now'])}")
    return {"type": "competitor", "brand": brand, "since": since,
            "text": f"{brand} {' and '.join(parts)} since {since}",
            "shifts": [{k: s[k] for k in ("metric", "baseline", "now", "delta_pp", "since")} for s in shifts]}


def _losses(d: _Data, brand=None, city=None, shifts=None, alerts=None):
    brand = brand or BRAND
    shifts = _competitor_shifts(d, city, own=brand) if shifts is None else shifts
    alerts = _stock_alerts(d, brand) if alerts is None else alerts
    _, _, _, kws_city = _consensus(d, brand) if d.rows is not None else ({}, {}, {}, None)
    groups = defaultdict(list)
    for c in d.cells:
        if city is None or c["city"] == city:
            groups[(c["keyword"], c["city"])].append(c)
    out = []
    for (kw, cty), cells in groups.items():
        ser = _series(d, cells, "organic", brand)
        cp = _change_point_full(ser, threshold=T_BY_METRIC["organic"])
        if not cp or cp[2] >= cp[1]:
            continue
        since, base, now = cp
        delta = (now - base) * 100
        if delta > LOSS_MIN_PP:
            continue
        vol = d.vols.get(kw, 0)
        tr = _trend_from_series(ser, d.latest)
        # store drill-down with the same `since`
        stores = []
        for s in sorted(sid for sid, v in d.stores.items() if v["city"] == cty):
            sser = _series(d, [c for c in cells if c["store_id"] == s], "organic", brand)
            before = [p["value"] for p in sser if p["day"] < since and p["value"] is not None]
            after = [p["value"] for p in sser if p["day"] >= since and p["value"] is not None]
            sb = mean(before) if before else None
            sn = mean(after) if after else None
            stores.append({"store_id": s, "store_name": d.stores[s]["name"], "baseline": sb, "now": sn,
                           "delta_pp": None if sb is None or sn is None else (sn - sb) * 100})
        causes = []
        by_brand = defaultdict(list)
        for s in shifts:
            if s["keyword"] == kw and s["city"] == cty and s["brand"] != brand:
                by_brand[s["brand"]].append(s)
        for b in sorted(by_brand, key=lambda b: -max(x["delta_pp"] for x in by_brand[b])):
            causes.append(_competitor_cause(d, b, by_brand[b], cells))
        sp = _trend_from_series(_series(d, cells, "sponsored", brand), d.latest)
        if sp["latest"] is not None and sp["prior7"] is not None and sp["delta_pp"] <= -ADS_DROP_PP:
            causes.append({"type": "ads", "latest": sp["latest"], "prior7": sp["prior7"], "delta_pp": sp["delta_pp"],
                           "text": f"Our sponsored share fell {_pct(sp['prior7'])} → {_pct(sp['latest'])} "
                                   f"({_pp(sp['delta_pp'])} vs the prior 7 days)"})
        by_pid = defaultdict(list)
        for a in alerts:
            if a["city"] == cty and kws_city is not None and kw in kws_city.get((a["product_id"], cty), set()):
                by_pid[a["product_id"]].append(a)
        for pid, al in sorted(by_pid.items()):
            al = sorted(al, key=lambda a: a["store_id"])
            st_since = min(a["oos_since"] for a in al)
            causes.append({"type": "stock", "product_id": pid, "title": al[0]["title"], "since": st_since,
                           "store_ids": [a["store_id"] for a in al], "store_names": [a["store_name"] for a in al],
                           "text": f"{al[0]['title']} ({pid}) out of stock at "
                                   f"{', '.join(a['store_name'] for a in al)} since {st_since}"})
        out.append({"keyword": kw, "city": cty, "store_id": None, "store_name": None,
                    "latest": tr["latest"], "prior7": tr["prior7"], "baseline": base, "now": now, "since": since,
                    "delta_pp": delta, "monthly_searches": vol, "impact": delta / 100 * vol,
                    "causes": causes, "stores": stores})
    out.sort(key=lambda x: (x["impact"], x["keyword"], x["city"]))
    return out


def losses(conn, brand=None, city=None):
    d = _Data(conn, city=city, rows=True)
    return _losses(d, brand, city)


# ----------------------------------------------------------------------------- headline / brief
def _short_title(title, brand):
    t = title or ""
    return t[len(brand) + 1:] if t.startswith(brand + " ") else t


def _headline(d: _Data, brand, city, loss_list, alerts, kpi):
    facts = []
    for L in loss_list:
        facts.append(f"{L['keyword']} · {L['city']}: organic first-screen share {_pct(L['baseline'])} → {_pct(L['now'])} "
                     f"since {_fmt_day(L['since'])} ({_pp(L['delta_pp'])}, impact ≈ {'−' if L['impact'] < 0 else ''}{abs(round(L['impact'])):,} searches/month)")
    for a in alerts:
        facts.append(f"{a['title']} ({a['product_id']}) out of stock at {a['store_name']} since "
                     f"{_fmt_day(a['oos_since'])} ({a['days_oos']} days)")
    o = kpi["organic"]
    facts.append(f"Organic first-screen share {_pct(o['latest'])} on {_fmt_day(o['latest_day'])} "
                 f"({_pp(o['delta_pp'])} vs prior 7 days)")
    s = kpi["sponsored"]
    facts.append(f"Sponsored first-screen share {_pct(s['latest'])} ({_pp(s['delta_pp'])} vs prior 7 days)")

    if loss_list:
        L = loss_list[0]
        head = (f"{L['keyword'][:1].upper() + L['keyword'][1:]} in {L['city']}: our first-screen organic share fell "
                f"from {_pct(L['baseline'])} to {_pct(L['now'])} since {_fmt_day(L['since'])}")
        clauses = []
        for c in L["causes"]:
            if c["type"] == "competitor":
                for sh in c["shifts"]:
                    if sh["metric"] == "sponsored":
                        if sh["now"] >= ALL_SLOTS_SHARE:
                            n = _ad_slots(d, [x for x in d.cells if x["keyword"] == L["keyword"]
                                              and x["city"] == L["city"]])
                            slots = "both ad slots" if n == 2 else "every ad slot" if n is None else f"all {n} ad slots"
                            clauses.append(f"{c['brand']} took {slots} ({_pct(sh['baseline'])} → {_pct(sh['now'])})")
                        else:
                            clauses.append(f"{c['brand']}'s ad share rose {_pct(sh['baseline'])} → {_pct(sh['now'])}")
                    else:
                        clauses.append(f"{c['brand']}'s organic share rose {_pct(sh['baseline'])} → {_pct(sh['now'])}")
            elif c["type"] == "ads":
                clauses.append(f"our own ad share fell {_pct(c['prior7'])} → {_pct(c['latest'])}")
            elif c["type"] == "stock":
                clauses.append(f"our {_short_title(c['title'], brand)} is out of stock at {_names(c['store_names'])}")
        if not clauses:
            clauses.append("no competitor, ad or stock change explains it yet")
        text = head + "; " + "; ".join(clauses) + "."
        return {"text": text, "severity": "bad", "facts": facts}
    if alerts:
        by_pid = defaultdict(list)
        for a in alerts:
            by_pid[a["product_id"]].append(a)
        pid, al = max(by_pid.items(), key=lambda kv: (len(kv[1]), kv[0]))
        since = min(a["oos_since"] for a in al)
        extra = f" (plus {len(by_pid) - 1} other SKU{'s' if len(by_pid) > 2 else ''})" if len(by_pid) > 1 else ""
        text = (f"Our {_short_title(al[0]['title'], brand)} has been out of stock at "
                f"{_names(a['store_name'] for a in al)} since {_fmt_day(since)}{extra}; first-screen organic share "
                f"otherwise {_pct(o['latest'])} ({_pp(o['delta_pp'])} vs the prior 7 days).")
        return {"text": text, "severity": "watch", "facts": facts}
    if o["latest"] is None:
        where = f" in {city}" if city else ""
        return {"text": f"No measured search data yet{where}, so there is nothing to report.",
                "severity": "watch", "facts": facts}
    text = (f"Steady: our first-screen organic share was {_pct(o['latest'])} on {_fmt_day(o['latest_day'])} "
            f"({_pp(o['delta_pp'])} vs the prior 7 days), with no sustained losses or stock-outs"
            + (f" in {city}" if city else "") + ".")
    return {"text": text, "severity": "good", "facts": facts}


def _kpis(d: _Data, brand, city):
    cells = _select(d.cells, city=city)
    out = {}
    for m in METRICS:
        ser = _series(d, cells, m, brand)
        out[m] = {**_trend_from_series(ser, d.latest), "series": ser}
    return out


def headline(conn, brand=None, city=None):
    brand = brand or BRAND
    d = _Data(conn, city=city, rows=True)
    alerts = _stock_alerts(d, brand, city)
    return _headline(d, brand, city, _losses(d, brand, city, alerts=alerts), alerts, _kpis(d, brand, city))


def brief(conn, brand=None, city=None):
    from netr.checks import coverage_report  # local import: checks must not depend on metrics at import time

    brand = brand or BRAND
    d = _Data(conn, rows=True)
    shifts = _competitor_shifts(d, city, own=brand)
    alerts = _stock_alerts(d, brand, city)
    loss_list = _losses(d, brand, city, shifts=shifts, alerts=alerts)
    kpis = _kpis(d, brand, city)
    head = _headline(d, brand, city, loss_list, alerts, kpis)
    return {"brand": brand, "latest_day": d.latest, "city": city, "cities": d.cities, "headline": head,
            "kpis": {m: {k: v for k, v in kpis[m].items() if k != "latest_day"} for m in METRICS},
            "losses": loss_list, "stock_alerts": alerts, "competitors": shifts,
            "coverage": coverage_report(conn)}
