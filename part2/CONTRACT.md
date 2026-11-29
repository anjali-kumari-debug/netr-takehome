# CONTRACT (frozen interfaces; every module builds to this)

Expected findings for the shipped seed (tests assert EQUALITY): `evals/expected_findings.json` (from `evals/oracle.py`).
Schema: `netr/db.py` (frozen; ask the main thread to change it). Brand: `netr.db.BRAND` (env `NETR_BRAND`, default `Peakfuel`).
**Never hardcode facts about the seed** (store ids, dates, brands other than BRAND, keywords). Everything is derived from data.

## 1. Cell status (written by `checks.py` into `cell_status`)
A cell = (store_id, keyword, day) for every store in `stores` × keyword in `keywords` × day in `crawl_days`.
Evaluated in this order:
| status | rule | measured_max_position |
|---|---|---|
| `unmeasured` | no accepted page 1 (task gave_up or never ran) | 0 |
| `suspect` | any accepted page whose echo (store_id/keyword/day/page) ≠ request; or positions not unique / not contiguous from 1 within fetched pages; or a page's n_results ≠ expected chunk size (min(8, total-(p-1)*8)); or pages disagree on `total` | 0 |
| `empty` | page 1 accepted with `total == 0` | 0 |
| `complete` | all pages 1..ceil(total/8) accepted, rows == total, positions 1..total | total |
| `first_screen_only` | page 1 accepted and valid, some deeper page gave_up / missing | max contiguous position fetched (≥ 8 if total ≥ 8) |

`reason` is a short human sentence (e.g. "pages 2–3 failed with HTTP 502 after 6 attempts; positions 9–20 not measured").

A page is **accepted** by the crawler only if HTTP 200, JSON parses, `total` key present and int, `results` is a list, and
(`total == 0` or `len(results) > 0`). `200` without `total` = `soft_empty_no_total` → retry.

## 2. Store aliases (written by `checks.py`)
Store B is an alias of A (A = lower store_id) iff they are in the same city AND for ≥ 90% of cells both measured with
status complete/first_screen_only, the ordered (position, product_id, sponsored, in_stock, price) list on the first screen is identical
(min 20 comparable cells). Same lat/lng is recorded as supporting evidence, not required. `evidence` = e.g.
"identical first screen in 168/168 cells; same coordinates (12.9784, 77.6408)".

## 3. Metrics (`metrics.py`); all shares are fractions 0..1, deltas in percentage points (pp) = ×100
Let a **measured cell** be a row of `v_cells` with status in (complete, first_screen_only). Empty cells: excluded from numerator and
denominator, reported in coverage as "measured, no results". First screen = positions 1..8.
- Cell organic share  `o_c(b)` = (#organic rows of brand b at pos ≤ 8) / (#organic rows at pos ≤ 8). Undefined if denominator 0.
- Cell sponsored share `s_c(b)` = (#sponsored rows of b at pos ≤ 8) / (#sponsored rows at pos ≤ 8). Undefined if denominator 0.
- Cell weight `w_c` = monthly_searches(keyword) / (#effective stores in the cell's city).
- Aggregate over any filter (brand, day range, keyword?, city?, store?):
  `value = Σ w_c·x_c / Σ w_c` over measured cells where x_c defined; `None` if no such cell (NEVER 0).
  `coverage = Σ w_c(measured or empty) / Σ w_c(all expected effective cells in filter)`.
- **Latest day** = `max(day)` in `cell_status` with ≥1 measured cell. Never wall clock.
- **Daily series**: one value per day (the aggregate restricted to that day).
- **Trend**: `latest` = value on latest day; `prior7` = mean of the daily values over the 7 days before latest (skip None); `delta_pp`.
- **Change point** for a daily series v_1..v_n (None skipped): earliest index d with ≥3 values before it (min_before=3) and ≥3 values
  from d on (min_after=3) such that for every i ≥ d, v_i − mean(v_<d) > T (or every < −T). Returns the day or None.
  **T by metric: organic 0.10, sponsored 0.20** (sponsored has only 2 slots per cell, so it is coarser/noisier).
  `baseline` = mean(v_<d), `now` = mean(v_≥d), `delta_pp = (now − baseline)×100`.
- **Competitor shifts**: for each (brand ≠ BRAND, keyword, city) and metric in {organic, sponsored}: run change point on the daily series;
  report if found and the shift is a GAIN for that brand; fields: baseline (mean before since), now (mean since..latest), delta_pp, since.
- **Stock consensus** per (product_id, store_id, day) over v_rows observations: `oos` if every observation is in_stock=0; `in_stock` if any is 1;
  `unknown` if no observation. **Stock alert** (BRAND SKUs only, effective stores): consensus oos on the latest ≥3 consecutive known
  days, the last of which is the latest day, and in_stock rate ≥ 0.8 over earlier known days (≥3 earlier known days). (3 not 2:
  ~28 single-keyword SKUs × 11 stores × 0.08² would give ~2 false alerts a day at 2.)
- **Losses** (city level): for each (keyword, city), the BRAND organic daily series must have a change point that is a LOSS (no
  latest-vs-prior7 fallback: one store slot = 16.7pp, so un-sustained moves are noise). Keep delta_pp ≤ −5.
  `impact = (delta_pp/100) × monthly_searches` (−16.5pp on 92k → −15,206). Sorted most negative first.
  Each loss carries `stores`: per effective store in that city, {store_id, store_name, baseline, now, delta_pp} using the same `since`
  (drill-down only, never listed as separate losses). Causes (each independently, any may apply):
  `competitor` (a competitor shift on that keyword+city gained organic or sponsored), `ads` (BRAND sponsored share latest < prior7 by ≥10pp),
  `stock` (a BRAND stock alert for a SKU that appears in that keyword's results at a store in that city).

## 4. Module interfaces (Python)
```python
# crawl.py
def crawl(db_path: str, base_url: str, days: list[str] | None = None, rps: float = 10.0,
          concurrency: int = 8, timeout: float = 4.0, max_attempts: int = 6) -> dict  # summary counters
# CLI: python -m netr.crawl [--base-url http://127.0.0.1:8765] [--db data/netr.db] [--days 2026-11-01..2026-11-14] [--rps 10]
#   days default: discovered? NO — API has no day listing; default = env NETR_DAYS or 2026-11-01..2026-11-14 (documented range).

# checks.py
def run_checks(conn) -> dict          # writes cell_status, store_aliases, meta; returns coverage_report(conn)
def coverage_report(conn) -> dict     # shape = /api/coverage
# CLI: python -m netr.checks [--db ...]   (prints a human summary, exit 0)

# metrics.py  (conn = sqlite3 connection with row_factory=Row; brand defaults to BRAND)
def latest_day(conn) -> str | None
def share(conn, metric: str, brand=None, day_from=None, day_to=None, keyword=None, city=None, store_id=None) -> dict
#   metric in {"organic","sponsored"} -> {"value": float|None, "coverage": float, "n_cells": int, "day_from","day_to"}
def daily_series(conn, metric, brand=None, keyword=None, city=None, store_id=None) -> list[dict]  # [{"day","value","coverage"}]
def trend(conn, metric, brand=None, keyword=None, city=None, store_id=None) -> dict
#   {"latest_day","latest","prior7","delta_pp","coverage_latest"}
def change_point(series: list[dict], threshold=0.10, min_before=3) -> str | None
def competitor_shifts(conn, city=None) -> list[dict]
#   [{"brand","keyword","city","metric","baseline","now","delta_pp","since"}]
def stock_status(conn, brand=None, store_id=None, day=None) -> list[dict]
#   [{"product_id","title","store_id","store_name","city","day","status"}]
def stock_alerts(conn, brand=None) -> list[dict]
#   [{"product_id","title","store_id","store_name","city","oos_since","days_oos","prior_in_stock_rate","keywords":[...]}]
def losses(conn, brand=None, city=None) -> list[dict]   # see §5 shape
def headline(conn, brand=None, city=None) -> dict       # {"text","severity":"good|watch|bad","facts":[...]}
def brief(conn, brand=None, city=None) -> dict          # /api/brief shape
```

## 5. HTTP API (FastAPI, `netr/api.py`, default port 8000, serves `web/dist` at `/`)
`GET /api/brief?city=` (city omitted = all cities)
```json
{"brand":"Peakfuel","latest_day":"2026-11-14","city":null,"cities":["Bengaluru","Pune"],
 "headline":{"text":"…one sentence…","severity":"bad","facts":["…"]},
 "kpis":{
   "organic":{"latest":0.41,"prior7":0.52,"delta_pp":-11.0,"coverage_latest":1.0,
              "series":[{"day":"2026-11-01","value":0.55,"coverage":1.0}]},
   "sponsored":{ "…same shape…" }},
 "losses":[{"keyword":"protein bar","city":"Bengaluru","store_id":null,"store_name":null,
            "latest":0.22,"prior7":0.33,"baseline":0.41,"now":0.24,"since":"2026-11-11","delta_pp":-17.0,"monthly_searches":92000,"impact":-15206,
            "causes":[{"type":"competitor","text":"Brawn took both ad slots since 2026-11-11","brand":"Brawn","since":"2026-11-11"},
                      {"type":"ads","text":"Our sponsored share fell 40pp → 0%"},
                      {"type":"stock","text":"P001 out of stock at Whitefield, Jayanagar since 2026-11-11"}]}],
 "stock_alerts":[{"product_id":"P001","title":"…","store_id":"S04","store_name":"Whitefield","city":"Bengaluru",
                  "oos_since":"2026-11-11","days_oos":4,"prior_in_stock_rate":0.95,"keywords":["protein bar","energy bar"]}],
 "competitors":[{"brand":"Brawn","keyword":"protein bar","city":"Bengaluru","metric":"sponsored",
                 "baseline":0.2,"now":1.0,"delta_pp":80.0,"since":"2026-11-11"}],
 "coverage":{ "…/api/coverage shape…" }}
```
`GET /api/coverage`
```json
{"trusted":true,"summary":"…one sentence…","latest_day":"2026-11-14",
 "cells":{"expected":2016,"effective_expected":1848,"complete":1800,"first_screen_only":70,"empty":28,"unmeasured":0,"suspect":0},
 "aliases":[{"store_id":"S07","canonical_store_id":"S03","evidence":"…"}],
 "gaps":[{"kind":"depth","day":"2026-11-09","store_ids":["S01"],"keywords":12,"text":"…"}],
 "notes":["…"]}
```
`trusted` = (latest day only) no `suspect`/`unmeasured` cells on effective stores and first-screen coverage ≥ 0.95. Older problems
are listed in `gaps`, they don't make today untrusted.
`GET /api/series?metric=organic&keyword=&city=&store_id=&brand=` → `daily_series` list.
`GET /api/serp?store_id=&keyword=&day=` → `{"cell": {...cell_status...}, "rows":[...]}`.
`POST /api/ask {"question": str, "history": [{"role","content"}]?}` →
```json
{"answer":"…markdown…","verified":true,"unverified_numbers":[],"latest_day":"2026-11-14",
 "tool_calls":[{"name":"get_trend","args":{},"result":{}}],"provider":"anthropic","model":"…","error":null}
```
If no model is configured: HTTP 200 with `error` set and a helpful `answer` ("Set ANTHROPIC_API_KEY…").

## 6. Ask-box tools (`netr/ask/tools.py`); JSON-schema'd, read-only connection, each result includes `coverage` where meaningful and `latest_day`
`list_scope()`, `get_share(metric, day_from?, day_to?, keyword?, city?, store_id?, brand?)`, `get_trend(metric, keyword?, city?, store_id?, brand?)`,
`get_series(...)`, `get_losses(city?)`, `get_competitor_shifts(city?)`, `get_stock(store_id?, day?, product_id?)`, `get_stock_alerts()`,
`get_serp(store_id, keyword, day)`, `get_product_rank(product_id|brand, keyword, store_id?, city?, day?)`, `get_prices(brand?, keyword?, city?, day?)`,
`get_coverage()`, `query_sql(sql)` (SELECT on whitelisted views/tables only, `mode=ro`, ≤200 rows, 2s).
Env: `LLM_PROVIDER` = `anthropic` (default; `ANTHROPIC_API_KEY`, `NETR_MODEL` default `claude-sonnet-5-5`) | `claude-cli` (local `claude -p`).
