"""Independent oracle. Computes CONTRACT.md metrics straight from quickshelf_mock.serp(),
with no SQL and no import of netr.metrics / netr.checks. Golden answers for evals and
oracle tests come from here, so a bug in metrics.py cannot also hide in its own tests.

Knowledge used ONLY here (test side): the mock's hidden config (_C) to know which cells
are genuinely unmeasurable (the Nov 9 depth outage) and which store is a duplicate.
"""
from __future__ import annotations

import importlib.util
from functools import lru_cache
from pathlib import Path
from statistics import mean

PART2 = Path(__file__).resolve().parents[1]
FS = 8


@lru_cache(maxsize=1)
def mock():
    spec = importlib.util.spec_from_file_location("quickshelf_mock_oracle", PART2 / "quickshelf_mock.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def stores():
    return {s[0]: {"name": s[1], "city": s[2]} for s in mock().STORES}


def aliases():
    return dict(mock()._C["alias"])  # {"S07": "S03"}


def effective_stores():
    a = aliases()
    return {k: v for k, v in stores().items() if k not in a}


def days():
    return list(mock().DAYS)


def keywords():
    return dict(mock().KEYWORDS)


@lru_cache(maxsize=None)
def rows(store, keyword, day):
    return tuple(mock().serp(store, keyword, day))


def expected_status(store, keyword, day):
    C = mock()._C
    r = rows(store, keyword, day)
    if not r:
        return "empty"
    if day == C["bad_day"] and store in C["bad_stores"] and len(r) > FS:
        return "first_screen_only"
    return "complete"


def _cell_share(store, kw, day, brand, metric):
    fs = [r for r in rows(store, kw, day) if r["position"] <= FS]
    pool = [r for r in fs if r["sponsored"] == (metric == "sponsored")]
    if not pool:
        return None
    return sum(1 for r in pool if r["brand"] == brand) / len(pool)


def share(metric, brand="Peakfuel", day_from=None, day_to=None, keyword=None, city=None, store_id=None):
    """Volume-weighted share per CONTRACT §3. Returns (value|None, coverage)."""
    eff = effective_stores()
    n_city = {}
    for s, v in eff.items():
        n_city[v["city"]] = n_city.get(v["city"], 0) + 1
    num = den = 0.0
    exp_w = meas_w = 0.0
    for s, v in eff.items():
        if city and v["city"] != city:
            continue
        if store_id and s != store_id:
            continue
        for kw, vol in keywords().items():
            if keyword and kw != keyword:
                continue
            w = vol / n_city[v["city"]]
            for d in days():
                if day_from and d < day_from:
                    continue
                if day_to and d > day_to:
                    continue
                exp_w += w
                meas_w += w  # every cell's first screen is measurable in this seed
                x = _cell_share(s, kw, d, brand, metric)
                if x is None:
                    continue
                num += w * x
                den += w
    return (num / den if den else None), (meas_w / exp_w if exp_w else 0.0)


def daily(metric, brand="Peakfuel", **f):
    return [(d, share(metric, brand, d, d, **f)[0]) for d in days()]


def trend(metric, brand="Peakfuel", **f):
    ser = daily(metric, brand, **f)
    latest_day, latest = ser[-1]
    prior = [v for _, v in ser[-8:-1] if v is not None]
    prior7 = mean(prior) if prior else None
    delta = None if latest is None or prior7 is None else (latest - prior7) * 100
    return {"latest_day": latest_day, "latest": latest, "prior7": prior7, "delta_pp": delta}


def stock_consensus(product_id, store, day):
    obs = [r["in_stock"] for kw in keywords() for r in rows(store, kw, day)
           if r["product_id"] == product_id and _measured(store, day, r["position"])]
    if not obs:
        return "unknown"
    return "in_stock" if any(obs) else "oos"


def _measured(store, day, position):
    C = mock()._C
    return not (day == C["bad_day"] and store in C["bad_stores"] and position > FS)


def lowest_price(brand, keyword, city, day):
    vals = [r["price"] for s, v in effective_stores().items() if v["city"] == city
            for r in rows(s, keyword, day) if r["brand"] == brand]
    return min(vals) if vals else None


if __name__ == "__main__":
    print("aliases", aliases())
    for city in ("Bengaluru", "Pune"):
        for kw in ("protein bar", "energy bar", "oats"):
            print(city, kw, "organic", trend("organic", keyword=kw, city=city))
            print(city, kw, "sponsored", trend("sponsored", keyword=kw, city=city))
    print("overall organic", trend("organic"))
    print("P001@S04", [stock_consensus("P001", "S04", d) for d in days()])
