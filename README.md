# Netr founding-engineer take-home

- **Part 1:** Zepto search data: [`part1_zepto/zepto_results.csv`](part1_zepto/zepto_results.csv) (900 rows: 3 localities x 10 keywords x top 30), code, raw responses, and the [half-page write-up](part1_zepto/HOWTO.md). The data is the app's own search API responses, recorded in a logged-in browser; I did not forge Zepto's request signature to call it from a script, and the write-up says so.
- **Part 2:** the Peakfuel morning brief (crawler → storage → checks → page → ask-box). Lives in [`part2/`](part2/).
- [`DISAGREEMENTS.md`](DISAGREEMENTS.md): where I overruled the AI. [`chat-logs/`](chat-logs/): the AI transcripts.

---

## Demo (60 seconds)

[![Peakfuel morning brief demo: headline, losses with causes, trust panel and the ask-box answering from the data](docs/demo.gif)](docs/demo.mp4)

The GIF plays inline. Click it for the full-quality MP4 ([`docs/demo.mp4`](docs/demo.mp4)). It was recorded against the real crawl (14 days, crawled with 3 forced kills), and the ask-box answers live on Claude Opus 5.5 via Amazon Bedrock.

---

## Part 2: how to run it

You need Python 3.10+ and `uv` (a plain-pip fallback is below). Node is **not** needed: the built page is committed in `web/dist`.

```bash
cd part2
make setup        # uv sync  (or: python -m venv .venv && .venv/bin/pip install -r requirements.txt)
make demo         # starts the mock, crawls 14 days, runs checks, serves http://127.0.0.1:8000
```

`make demo` runs the four steps below in one go. To run them yourself, use separate terminals:

```bash
make mock         # QuickShelf on :8765
make crawl        # days default to the documented range 2026-11-01..14 (the API has no day listing; override with --days or NETR_DAYS). ≈12 minutes for the full 14 days (rate-limited to ~10 req/s). Ctrl-C or kill -9 any time; re-run to resume.
make check        # trust checks → prints what was / wasn't measured
make serve        # http://127.0.0.1:8000
```

**Ask-box model.** Choose with `LLM_PROVIDER`:

| `LLM_PROVIDER` | Credentials | Model |
|---|---|---|
| `anthropic` (default) | `ANTHROPIC_API_KEY` | `NETR_MODEL`, default `claude-sonnet-5-5` |
| `bedrock` | your normal AWS credential chain (`~/.aws`, env vars, SSO, role) plus `AWS_REGION` (default `us-east-1`); install with `uv sync --extra bedrock` | `NETR_BEDROCK_MODEL`, default `us.anthropic.claude-opus-5-5` (an inference-profile id uses Bedrock InvokeModel; a plain `anthropic.*` id uses the Bedrock Messages endpoint) |
| `claude-cli` | a logged-in local `claude` CLI | Sonnet |

With no credentials, the page still works and the ask-box says what to set. If the model isn't available on your account, set the model variable; the error says so. If an endpoint rejects an optional request feature (HTTP 400), the client falls back to the plain request shape.

**Tests and proofs**

| Command | What it proves |
|---|---|
| `make test` | 169 fast unit tests: crawler, checks, metrics (against an independent oracle), API, ask tools, the SQL sandbox, verify.py |
| `make chaos` | crawls while killing the crawler with SIGKILL 3 times at random moments, then proves: every page equals the mock's ground truth, no completed page was fetched twice, and the only gave-ups are pages that can't be fetched |
| `make test-live` | crawl + checks against the real mock, plus **variant seeds** (a moved store, a new duplicate store, a different outage day, a new empty search), detected with no code changes |
| `make eval` | 30 golden questions to the ask-box, scored against answers computed independently from the mock |

---

## Part 2: what it does, and the main choices

```
quickshelf_mock ──► crawl.py ──► SQLite (data/netr.db) ──► checks.py ──► metrics.py ──► FastAPI ──► React page
                    resumable     raw_pages (every attempt)   cell_status     shares, trends,   /api/*      + ask-box
                    task queue    pages, serp_rows, tasks     store_aliases   change points,               (tools → verify)
                                                                              stock, headline
```

### Crawler: `netr/crawl.py`
- **Resumable by construction.** Work is a `tasks` table, one row per (store, keyword, day, page). Each accepted page is written in **one transaction**: its raw body, its parsed rows and its task status. A `kill -9` can only lose in-flight requests. On restart, `in_flight` tasks go back to `pending` and it prints `resuming: N/M pages done`. Running it again after it finishes sends 2 requests.
- **Assumes the platform lies.** The mock fails in several ways; each is handled on its own terms:

  | Failure | Handling |
  |---|---|
  | `429` with `Retry-After` | pauses **all** workers; does not count as a failed attempt |
  | 3% `500`s | retried with exponential backoff and jitter |
  | 4% `200 OK` with empty results and **no `total`** ("soft failure") | rejected and retried; a real empty search always carries `total: 0` |
  | A store that sometimes sleeps 8s | 4s timeout at first, ≥12s from the 3rd attempt, so a slow store still finishes |
  | Deep pages that always `502` on one day | give up after 6 attempts, recorded with the reason |
  | Server gone entirely | stops after 120s, saves progress, exits 2 |

- **Every HTTP attempt is kept** (`raw_pages`, append-only), so any number can be traced to the bytes it came from.
- Full run: about 6,900 requests in about 12 minutes, **0 × 429**, and 100% of accepted pages equal to the mock's ground truth.

### Storage: SQLite in WAL mode
One file, no install, ACID transactions, one writer and many readers. That is the right size for 2k cells a day. The API and the ask-box open it **read-only**. Storage is three layers: raw (`raw_pages`), parsed (`pages`, `serp_rows`), and judged (`cell_status`, `store_aliases`), with read views on top (`v_cells`, `v_rows`). The views only expose data the checks trust.

### Checks: `netr/checks.py`. Nothing is shown before this runs.
Every expected (store, keyword, day) cell gets one status:
- `complete`
- `first_screen_only`: page 1 is fine, deeper pages failed
- `empty`: the search really returned 0 results
- `unmeasured`
- `suspect`: the response's store/day/keyword doesn't match the request, positions have gaps, or pages disagree on `total`

The checks also detect **duplicate stores generically**: two stores in the same city with identical first screens in ≥90% of cells. In this data, S07 "Indiranagar 100ft Rd" duplicates S03 at the same coordinates in 168 of 168 cells, so it is counted once instead of double-weighting Indiranagar. The page's "What we measured" panel lists every gap in plain words, for example: *"Nov 9: positions 9+ not measured at 5 Bengaluru stores (HTTP 502), first screen complete."*

**Rule: unmeasured is `null`, never 0.** "Matcha powder in Pune returned no results" is reported as measured-with-no-results. It is not a 0% share.

### Metrics: `netr/metrics.py`
- **Headline metric:** first-screen share (positions 1–8). **Organic and sponsored are always separate.** Organic share = our organic slots ÷ all organic slots on the first screen. Sponsored share is the same for ad slots.
- **Weighting:** each cell weighs `monthly_searches ÷ stores in the city`, so "protein bar" (92k searches a month) counts 38× "matcha powder". Every aggregate carries a **coverage** figure.
- **"Since when":** a generic change point, the earliest day after which every day stays more than T away from the earlier mean, with at least 3 days on each side. T is 10pp for organic and 20pp for sponsored, because sponsored has only 2 slots per cell and is noisier. No dates are hard-coded; variant-seed tests check this.
- **Stock:** consensus per store and day across every keyword's results (a SKU is OOS only if *every* sighting says OOS). Not seen means *unknown*, not in stock. An alert needs 3 OOS days in a row after at least 80% in stock before. That threshold comes from the arithmetic: 28 single-keyword SKUs × 11 stores × 8% random OOS² would give about 2 false alerts a day with a 2-day rule.
- **Losses** need a sustained change point. A one-day wobble isn't a loss, since one store slot is 16.7pp. Each loss is tagged with causes checked separately: **competitor** (who gained organic share or ad slots, and since when), **our ads** (our sponsored share fell), **our stock** (our SKU OOS in that city).

On this data the page leads with:
> **Protein bar in Bengaluru: our first-screen organic share fell from 41% to 24% since Nov 11; Brawn took both ad slots (20% → 100%); our Chocolate Protein Bar Small is out of stock at Whitefield and Jayanagar.**

The headline is written by **deterministic rules, not the LLM**. The one sentence a brand manager reads in 30 seconds must never be made up.

### The page: `web/` (React + TypeScript, no chart library)
Top to bottom:
1. The headline.
2. Two KPI tiles, *earned* and *paid*, each with Δ vs the prior 7 days and a 14-day sparkline.
3. "Where we lost ground", with cause chips and store drill-down.
4. Stock alerts.
5. Competitor moves.
6. "What we measured" (the trust panel).
7. The ask-box.

It has a city filter. "Data for Nov 14" is shown prominently, because the latest crawled day is not today.

### Ask-box: `netr/ask/`
The model never sees raw tables. It calls **13 typed, read-only tools** (share, trend, losses, competitor shifts, stock, SERP, product rank, prices, coverage, and so on). Each tool returns values with **coverage**, precomputed deltas, and explicit `"not measured"` notes. A last-resort `query_sql` tool runs on a `mode=ro` connection; a `sqlite3` authorizer restricts it to whitelisted views, with a 2s timeout and a 200-row cap, and tests cover each blocked attack. One agent loop serves both providers (Anthropic API, or the local `claude` CLI).

**How we know its answers are right:**
1. **`verify.py` checks every answer.** Every number in the answer must match a number in the tool results it was built from: units are respected, rounding tolerance is applied, and dates, ranks and ids are ignored. If anything is unmatched, the answer gets an **"Unverified numbers: …"** badge, and the agent gets one repair turn first.
2. **"How I got this"** under each answer shows the exact tool calls and data.
3. **`make eval`**: 30 golden questions whose answers are computed **independently** from the mock's ground truth (`evals/oracle.py` never imports the metrics code). They include traps: the duplicate store, the Nov 9 depth gap, the empty matcha search, "yesterday" meaning the latest day, prices and discounts, "since when", and four questions it must refuse (Zepto sales, revenue, forecasts, Blinkit). Latest runs: `evals/results.json` (local Claude Code CLI, Sonnet) and `evals/results_bedrock.json` (Amazon Bedrock, Claude Opus 5.5, through the same SDK request path as `ANTHROPIC_API_KEY`). The direct `ANTHROPIC_API_KEY` endpoint itself is covered by a replay test of the Anthropic `tool_use` wire format.
4. **Tests** for every tool against oracle values, and a replay test of the exact Anthropic `tool_use` wire format.

---

## A note on the test oracle
The tests and evals compute ground truth from `quickshelf_mock.serp()`. To know which cells genuinely can't be fetched (the Nov 9 outage) and which store is a duplicate, `evals/oracle.py` and `tests/variant_mock.py` read the mock's hidden config. That happens **on the test side only**. Product code (`netr/`) never reads it, and the variant-seed tests prove the detection is generic.

## What I chose to leave out
- **Auth, multi-tenant brands, scheduling.** It's one brand and one local DB. The brand is set by `NETR_BRAND`.
- **Price and discount analytics on the page.** The data is crawled and the ask-box answers price questions, but the 30-second page stays on visibility and stock.
- **Position-weighted visibility scores.** Share of the first screen is easier to explain and to trust. Rank beyond position 8 is available through the ask-box.
- **An LLM-written headline,** for the trust reason above.
- **Postgres, queues, Docker.** They aren't needed at 6k requests a day. They are the first things to add at scale (below).

## Running this every night for 40 stores × 150 keywords × 4 times a day
That's 24,000 searches per crawl, or about 72k page requests, **≈290k requests a day**, about 20× today.
1. **Scheduler and queue instead of one process.** A cron or Airflow trigger enqueues (store, keyword, slot, page) tasks into a durable queue: Postgres `SKIP LOCKED` to start, SQS or Redis Streams later. A fleet of stateless workers takes from it. The same idempotent "accept page = one transaction" rule applies.
2. **Rate budgets per platform and geography**, held in a shared store (Redis token bucket), plus adaptive concurrency that backs off on 429s and slowdowns. On real platforms: residential IPs pinned to each store's area, session pools, and a priority order so the top keywords at the top stores crawl first.
3. **Storage:** Postgres for tasks and metadata. Parsed rows go to a columnar store (ClickHouse or BigQuery) **partitioned by day and crawl slot**. Raw bodies go to object storage (S3) with a pointer, kept for 30–90 days for re-parsing and audits.
4. **Checks become gates and alerts.** Coverage per crawl slot is a monitored metric: alert when it drops more than 2% below the last 7 days, or when a store goes suspect. A crawl slot is **published only if it passes**; otherwise the page shows the last good slot and says so.
5. **Incremental metrics**, materialized per slot rather than recomputed per request. Change points run on a nightly job.
6. **Observability:** per-platform dashboards for requests, error mix, 429 rate, latency, and the depth of the queue of pages still to fetch. The raw log already has every field these need.

## Where I disagreed with the AI's code
These were caught in review during the build. Some I caught; some a second-opinion reviewer model caught in the first agent's output. Who caught what is in [`DISAGREEMENTS.md`](DISAGREEMENTS.md) and the chat logs.
1. **A hard-coded change point.** The AI's first rule used Nov 1–10 as the baseline because it had read the mock's hidden config. Replaced with a generic change point.
2. **Stock alerts.** The first rule would have raised about 2 false alerts a day and counted unseen SKUs as in stock. Replaced with consensus-based stock and 3-day alerts.
3. **Losses.** The first rule would have listed noise. Replaced with losses that need a sustained change point.
4. **Sponsored threshold.** Raised to 20pp, because ads have only 2 slots per cell.
5. **Crawler wait.** The crawler waited forever on a dead server. Added an outage budget.
6. **Unproven API features.** The ask-box turned on API features nobody had tested against the live API. It now falls back to a plain request on an HTTP 400.
7. **CLI flags.** The `--bare` CLI flag broke auth. Replaced with `--safe-mode` plus isolation.
8. **The research report.** It was about the wrong company entirely, so I discarded it.

## Repo map
```
part2/netr/{db,crawl,checks,metrics,api}.py   part2/netr/ask/{tools,llm,agent,verify}.py
part2/web/ (src + committed dist)             part2/evals/{oracle.py,questions.json,run_evals.py}
part2/tests/ (unit, live, variants)           part2/scripts/{chaos_restart,compare_dbs}.py
part2/CONTRACT.md  (the frozen interface spec the parallel agents built against)
```
