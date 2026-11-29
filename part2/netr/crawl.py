"""Resumable QuickShelf crawler (CONTRACT §1 acceptance rule, §4 interface).

Design
------
* Work queue lives in SQLite (`tasks`). Page-1 tasks are seeded for every store x keyword x day
  (INSERT OR IGNORE), deeper pages are enqueued when page 1 reveals `total`.
* One writer: all SQLite writes happen on the event-loop thread through one connection, so they are
  serialized by construction. Workers only do HTTP and hand results back by `await`ing the writer
  methods (which never yield mid-transaction).
* Every HTTP attempt is appended to `raw_pages`. An accepted page is written in ONE transaction
  (raw_pages + pages + serp_rows + task=done + enqueue deeper pages), so SIGKILL can only lose
  in-flight requests. On start, `in_flight` tasks go back to `pending`.
* Politeness: a shared token bucket at `rps` (burst 1) plus a global pause gate. A 429 pauses ALL
  workers for Retry-After seconds; connection refused/reset pauses all workers with 1,2,4..10s
  backoff. Neither counts as an attempt.
* Retryable failures (5xx, timeout, bad/soft-empty bodies) are re-queued with exponential backoff
  + jitter; attempts 1-2 use `timeout`, attempts >= 3 use max(timeout, 12s). After `max_attempts`
  counted failures the task is `gave_up`. Other 4xx give up immediately.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import signal
import sys
import time
from collections import Counter
from datetime import date, datetime, timedelta, timezone

import httpx

from . import db as dbmod

PAGE_SIZE = dbmod.PAGE_SIZE
DOC_MAX_PAGES = 3                 # "Pages run 1 to 3 at most" (QUICKSHELF_API.md); exceeding it only warns
DEFAULT_DAYS = "2026-11-01..2026-11-14"   # documented range; the API has no day listing
SLOW_TIMEOUT = 12.0               # escalated per-request timeout for attempts >= 3
BACKOFF_BASE = 0.5
BACKOFF_CAP = 8.0
CONN_PAUSE_CAP = 10.0
DEFAULT_MAX_OUTAGE = 120.0        # stop if the server is unreachable continuously this long (env NETR_MAX_OUTAGE)
EXIT_UNREACHABLE = 2
PROGRESS_EVERY = 5.0


# ----------------------------------------------------------------------------- pure helpers
def log_line(msg: str) -> None:
    """Progress/log output; flushed per line so it is visible through pipes and survives SIGKILL."""
    print(msg, flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def parse_days(spec: str) -> list[str]:
    """'2026-11-01..2026-11-14' (inclusive range) or comma-separated list of ISO days."""
    spec = spec.strip()
    if ".." in spec:
        a, b = (s.strip() for s in spec.split("..", 1))
        d0, d1 = date.fromisoformat(a), date.fromisoformat(b)
        if d1 < d0:
            raise ValueError(f"empty day range: {spec}")
        return [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
    out = [date.fromisoformat(s.strip()).isoformat() for s in spec.split(",") if s.strip()]
    if not out:
        raise ValueError("no days given")
    return out


def default_days() -> list[str]:
    return parse_days(os.environ.get("NETR_DAYS") or DEFAULT_DAYS)


def expected_pages(total: int) -> int:
    return max(1, math.ceil(total / PAGE_SIZE))


def timeout_for(attempt: int, base: float) -> float:
    """attempt is 1-based (counted failures so far + 1)."""
    return base if attempt <= 2 else max(base, SLOW_TIMEOUT)


def backoff_delay(attempt: int, rng: random.Random | None = None,
                  base: float = BACKOFF_BASE, cap: float = BACKOFF_CAP) -> float:
    """Delay before retry after the `attempt`-th counted failure: exponential, capped, +/-50% jitter."""
    raw = min(cap, base * (2 ** (max(1, attempt) - 1)))
    r = (rng or random).random()
    return raw * (0.5 + r)        # in [raw/2, 1.5*raw)


def conn_pause(consecutive: int) -> float:
    """Global pause after the n-th consecutive connection failure: 1, 2, 4, 8, 10, 10..."""
    return min(CONN_PAUSE_CAP, 2.0 ** (max(1, consecutive) - 1))


def parse_retry_after(value: str | None, default: float = 1.0) -> float:
    try:
        v = float(value)  # type: ignore[arg-type]
        return v if v >= 0 and math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def validate_page(http_status: int, body: str | None) -> tuple[dict | None, str | None]:
    """CONTRACT §1 acceptance rule. Returns (parsed, None) if accepted else (None, error_code)."""
    if http_status != 200:
        return None, f"http_{http_status}"
    try:
        data = json.loads(body or "")
    except (ValueError, TypeError):
        return None, "bad_json"
    if not isinstance(data, dict):
        return None, "bad_json_shape"
    if "total" not in data or data["total"] is None:
        return None, "soft_empty_no_total"
    total = data["total"]
    if isinstance(total, bool) or not isinstance(total, int) or total < 0:
        return None, "bad_total"
    results = data.get("results")
    if not isinstance(results, list):
        return None, "bad_results"
    if total > 0 and len(results) == 0:
        return None, "soft_empty_results"
    for r in results:
        if not (isinstance(r, dict) and isinstance(r.get("position"), int)
                and not isinstance(r.get("position"), bool) and isinstance(r.get("product_id"), str)):
            return None, "bad_result_row"
    return data, None


def _b(v) -> int | None:
    return None if v is None else int(bool(v))


def _num(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


# ----------------------------------------------------------------------------- DB (writer) helpers
def seed_tasks(conn, store_ids, keywords, days) -> int:
    """INSERT OR IGNORE page-1 tasks. Returns how many were new."""
    ts = now_iso()
    before = conn.total_changes
    conn.executemany(
        "INSERT OR IGNORE INTO tasks(store_id, keyword, day, page, status, attempts, updated_at) "
        "VALUES (?,?,?,1,'pending',0,?)",
        [(s, k, d, ts) for s in store_ids for k in keywords for d in days])
    conn.commit()
    return conn.total_changes - before


def reset_in_flight(conn) -> int:
    cur = conn.execute("UPDATE tasks SET status='pending', updated_at=? WHERE status='in_flight'", (now_iso(),))
    conn.execute("UPDATE runs SET status='interrupted', finished_at=COALESCE(finished_at, ?) "
                 "WHERE status='running'", (now_iso(),))
    conn.commit()
    return cur.rowcount


def task_counts(conn, days=None) -> Counter:
    q = "SELECT status, COUNT(*) n FROM tasks"
    args: list = []
    if days:
        q += " WHERE day IN (%s)" % ",".join("?" * len(days))
        args = list(days)
    return Counter({r[0]: r[1] for r in conn.execute(q + " GROUP BY status", args)})


class Writer:
    """The only code that writes to SQLite during a crawl. Called from the event-loop thread only."""

    def __init__(self, conn, run_id: int | None):
        self.conn, self.run_id = conn, run_id

    def _raw(self, t, http_status, body, error, accepted, latency_ms) -> int:
        cur = self.conn.execute(
            "INSERT INTO raw_pages(run_id, store_id, keyword, day, page, http_status, body, error, accepted, "
            "latency_ms, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (self.run_id, *t, http_status, body, error, accepted, latency_ms, now_iso()))
        return cur.lastrowid

    def claim(self, t) -> None:
        self.conn.execute("UPDATE tasks SET status='in_flight', updated_at=? "
                          "WHERE store_id=? AND keyword=? AND day=? AND page=? AND status='pending'",
                          (now_iso(), *t))
        self.conn.commit()

    def record_uncounted(self, t, http_status, body, error, latency_ms) -> None:
        """429 / connection error: logged, does not count as an attempt, task stays in_flight (requeued)."""
        with self.conn:
            self._raw(t, http_status, body, error, 0, latency_ms)

    def record_failure(self, t, http_status, body, error, latency_ms, give_up_now: bool,
                       max_attempts: int) -> tuple[int, bool]:
        """Counted failure. Returns (attempts, gave_up)."""
        with self.conn:
            self._raw(t, http_status, body, error, 0, latency_ms)
            row = self.conn.execute("SELECT attempts FROM tasks WHERE store_id=? AND keyword=? AND day=? AND page=?",
                                    t).fetchone()
            attempts = (row[0] if row else 0) + 1
            gave_up = give_up_now or attempts >= max_attempts
            self.conn.execute(
                "UPDATE tasks SET attempts=?, last_error=?, status=?, updated_at=? "
                "WHERE store_id=? AND keyword=? AND day=? AND page=? AND status!='done'",
                (attempts, error, "gave_up" if gave_up else "in_flight", now_iso(), *t))
        return attempts, gave_up

    def accept(self, t, http_status, body, data, latency_ms) -> list[tuple] | None:
        """ONE transaction. Returns new deeper-page tasks enqueued, or None if task was already done."""
        store_id, keyword, day, page = t
        ts = now_iso()
        with self.conn:
            cur = self.conn.execute(
                "UPDATE tasks SET status='done', last_error=NULL, updated_at=? "
                "WHERE store_id=? AND keyword=? AND day=? AND page=? AND status!='done'", (ts, *t))
            if cur.rowcount == 0:   # already done (should not happen): log attempt, never double-accept
                self._raw(t, http_status, body, "duplicate_already_done", 0, latency_ms)
                return None
            raw_id = self._raw(t, http_status, body, None, 1, latency_ms)
            results = data["results"]
            self.conn.execute(
                "INSERT OR REPLACE INTO pages(store_id, keyword, day, page, raw_page_id, total, has_next, "
                "echo_store_id, echo_keyword, echo_day, echo_page, n_results, fetched_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*t, raw_id, data["total"], _b(data.get("has_next")) or 0,
                 data.get("store_id"), data.get("keyword"), data.get("day"),
                 data.get("page") if isinstance(data.get("page"), int) else None,
                 len(results), ts))
            self.conn.execute("DELETE FROM serp_rows WHERE store_id=? AND keyword=? AND day=? AND page=?", t)
            # OR IGNORE: a duplicate position never overwrites another row; n_results vs row count exposes it.
            self.conn.executemany(
                "INSERT OR IGNORE INTO serp_rows(store_id, keyword, day, position, page, product_id, title, brand, "
                "price, mrp, in_stock, sponsored) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                [(store_id, keyword, day, r["position"], page, r["product_id"], r.get("title"), r.get("brand"),
                  _num(r.get("price")), _num(r.get("mrp")), _b(r.get("in_stock")), _b(r.get("sponsored")))
                 for r in results])
            new: list[tuple] = []
            if page == 1:
                n = expected_pages(data["total"])
                for p in range(2, n + 1):
                    c = self.conn.execute(
                        "INSERT OR IGNORE INTO tasks(store_id, keyword, day, page, status, attempts, updated_at) "
                        "VALUES (?,?,?,?,'pending',0,?)", (store_id, keyword, day, p, ts))
                    if c.rowcount:
                        new.append((store_id, keyword, day, p))
        return new


# ----------------------------------------------------------------------------- politeness
class Gate:
    """Shared token bucket (burst 1) + global pause. acquire() returns when a request may be sent."""

    def __init__(self, rps: float, clock=time.monotonic, sleep=asyncio.sleep):
        self.interval = 1.0 / rps if rps and rps > 0 else 0.0
        self.clock, self.sleep = clock, sleep
        self.next_t = 0.0
        self.pause_until = 0.0
        self.lock = asyncio.Lock()

    def pause(self, seconds: float) -> None:
        self.pause_until = max(self.pause_until, self.clock() + seconds)

    async def acquire(self) -> None:
        async with self.lock:
            while True:
                now = self.clock()
                t = max(now, self.next_t, self.pause_until)
                if t > now:
                    await self.sleep(t - now)
                    continue      # re-check: a pause may have been extended while we slept
                self.next_t = now + self.interval
                return


# ----------------------------------------------------------------------------- crawler
class Crawler:
    def __init__(self, conn, base_url, days, rps, concurrency, timeout, max_attempts,
                 transport=None, log=log_line, rng=None, backoff_scale=1.0, max_outage=None):
        self.conn, self.base_url = conn, base_url.rstrip("/")
        self.days, self.rps, self.concurrency = days, rps, concurrency
        self.timeout, self.max_attempts = timeout, max_attempts
        self.transport, self.log = transport, log
        self.rng = rng or random.Random()
        self.backoff_scale = backoff_scale   # tests shrink all retry/pause delays
        self.crashed: BaseException | None = None
        self.max_outage = float(max_outage if max_outage is not None
                                else os.environ.get("NETR_MAX_OUTAGE", DEFAULT_MAX_OUTAGE))
        self.outage_since: float | None = None   # monotonic time of the first conn failure in the current outage
        self.stop_reason: str | None = None
        self.main_task: asyncio.Task | None = None
        self.gate = Gate(rps)
        self.stats = Counter()
        self.errors = Counter()          # every non-accepted attempt by error code
        self.gave_up: list[dict] = []
        self.conn_fail_streak = 0
        self.stop = asyncio.Event()
        self.interrupted = False
        self.queue: asyncio.Queue = asyncio.Queue()
        self.outstanding = 0
        self.done_evt = asyncio.Event()
        self.writer: Writer | None = None
        self.timers: list[asyncio.TimerHandle] = []

    # -- low level HTTP (one attempt) -------------------------------------------------------------
    async def _attempt(self, client, path, params, attempt):
        """Returns (kind, http_status, body, error, latency_ms, retry_after). kind in ok|retry|pause|conn|fatal."""
        await self.gate.acquire()
        t0 = time.monotonic()
        self.stats["requests"] += 1
        try:
            resp = await client.get(path, params=params, timeout=timeout_for(attempt, self.timeout))
        except httpx.TimeoutException:
            return "retry", None, None, "timeout", int((time.monotonic() - t0) * 1000), None
        except (httpx.ConnectError, httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError,
                httpx.CloseError) as e:
            return "conn", None, None, "conn_error", int((time.monotonic() - t0) * 1000), type(e).__name__
        except httpx.HTTPError as e:      # anything else transport-level: counted, retried
            return "retry", None, None, "transport_" + type(e).__name__, int((time.monotonic() - t0) * 1000), None
        lat = int((time.monotonic() - t0) * 1000)
        body = resp.text
        if resp.status_code == 429:
            return "pause", 429, body, "http_429", lat, parse_retry_after(resp.headers.get("Retry-After"))
        if 400 <= resp.status_code < 500:
            return "fatal", resp.status_code, body, f"http_{resp.status_code}", lat, None
        return "checked", resp.status_code, body, None, lat, None

    def request_stop(self, reason: str) -> None:
        """Stop promptly from anywhere (signal handler, worker): wakes the main task even mid-sleep."""
        if self.stop_reason is None:
            self.stop_reason = reason
        if self.stop.is_set():
            return                 # cancel at most once, so cleanup in run() is never interrupted
        self.stop.set()
        # Wake the main task if it is sleeping (gate pause, waiting on workers). Never cancel it from inside
        # itself: it checks `stop` before its next request, and a self-cancel would fire during cleanup.
        if (self.main_task is not None and not self.main_task.done()
                and asyncio.current_task() is not self.main_task):
            self.main_task.cancel()

    def _reachable(self) -> None:
        self.conn_fail_streak = 0
        self.outage_since = None

    def _on_pause(self, kind, retry_after):
        if kind == "pause":
            self.stats["rate_limited_429"] += 1
            self.gate.pause(retry_after)
        else:
            self.conn_fail_streak += 1
            self.stats["conn_errors"] += 1
            now = time.monotonic()
            if self.outage_since is None:
                self.outage_since = now
            elif now - self.outage_since > self.max_outage:
                self.log(f"server unreachable for {self.max_outage:g}s; progress saved, re-run to resume")
                self.request_stop("server_unreachable")
                return
            self.gate.pause(conn_pause(self.conn_fail_streak) * self.backoff_scale)

    async def fetch_list(self, client, path, key) -> list:
        """/v1/stores, /v1/keywords with the same retry rules (no DB task; raises after max_attempts)."""
        attempts = 0
        while True:
            if self.stop.is_set():
                raise KeyboardInterrupt
            self.stats["list_requests"] += 1
            kind, st, body, err, lat, extra = await self._attempt(client, path, None, attempts + 1)
            if kind in ("pause", "conn"):
                self.errors[err] += 1
                self._on_pause(kind, extra)
                continue
            self._reachable()
            if kind == "checked":
                try:
                    data = json.loads(body)
                    items = data[key]
                    if st == 200 and isinstance(items, list):
                        return items
                    err = f"http_{st}" if st != 200 else "bad_results"
                except (ValueError, TypeError, KeyError):
                    err = f"http_{st}" if st != 200 else "bad_json"
            self.errors[err] += 1
            attempts += 1
            if kind == "fatal" or attempts >= self.max_attempts:
                raise RuntimeError(f"GET {path} failed after {attempts} attempts: {err}")
            self.stats["retries"] += 1
            await asyncio.sleep(backoff_delay(attempts, self.rng) * self.backoff_scale)

    # -- task processing -------------------------------------------------------------------------
    def _requeue_later(self, t, delay):
        h = asyncio.get_running_loop().call_later(delay, self.queue.put_nowait, t)
        self.timers.append(h)

    def _finish_one(self):
        self.outstanding -= 1
        if self.outstanding <= 0:
            self.done_evt.set()

    async def process(self, client, t):
        store_id, keyword, day, page = t
        row = self.conn.execute("SELECT attempts, status FROM tasks WHERE store_id=? AND keyword=? AND day=? AND page=?",
                                t).fetchone()
        if row is None or row[1] in ("done", "gave_up"):
            self._finish_one()
            return
        self.writer.claim(t)
        params = {"store": store_id, "keyword": keyword, "day": day, "page": page}
        kind, st, body, err, lat, extra = await self._attempt(client, "/v1/search", params, row[0] + 1)
        if kind in ("pause", "conn"):
            self.errors[err] += 1
            self.writer.record_uncounted(t, st, body, err, lat)
            self._on_pause(kind, extra)
            self.queue.put_nowait(t)          # retry right after the gate reopens; not an attempt
            return
        self._reachable()
        data = None
        if kind == "checked":
            data, err = validate_page(st, body)
        if data is not None:
            new = self.writer.accept(t, st, body, data, lat)
            self.stats["accepted"] += 1
            if new:
                if page == 1 and len(new) + 1 > DOC_MAX_PAGES:
                    self.log(f"warning: {store_id}/{keyword}/{day} total={data['total']} implies "
                             f"{len(new) + 1} pages > documented max {DOC_MAX_PAGES}")
                self.outstanding += len(new)          # increment BEFORE finishing page 1
                for n in new:
                    self.queue.put_nowait(n)
            self._finish_one()
            return
        self.errors[err] += 1
        attempts, gave_up = self.writer.record_failure(t, st, body, err, lat, kind == "fatal", self.max_attempts)
        if gave_up:
            self.gave_up.append({"store_id": store_id, "keyword": keyword, "day": day, "page": page,
                                 "attempts": attempts, "last_error": err})
            self._finish_one()
        else:
            self.stats["retries"] += 1
            self._requeue_later(t, backoff_delay(attempts, self.rng) * self.backoff_scale)

    async def worker(self, client):
        while True:
            t = await self.queue.get()
            try:
                await self.process(client, t)
            except asyncio.CancelledError:
                raise
            except Exception as e:          # a bug must not hang the pool: stop the run loudly
                self.log(f"error: worker crashed on {t}: {e!r}")
                self.crashed = e
                self.stop.set()
                raise
            finally:
                self.queue.task_done()

    async def progress(self, total_fn, t0):
        last_req, last_t = 0, time.monotonic()
        while True:
            await asyncio.sleep(PROGRESS_EVERY)
            c = total_fn()
            now = time.monotonic()
            rate = (self.stats["requests"] - last_req) / max(1e-9, now - last_t)
            last_req, last_t = self.stats["requests"], now
            total = sum(c.values())
            self.log(f"progress: {c.get('done', 0)}/{total} done, {c.get('gave_up', 0)} gave_up, "
                     f"{self.outstanding} outstanding | {rate:.1f} req/s | retries {self.stats['retries']} "
                     f"| 429s {self.stats['rate_limited_429']} | conn_err {self.stats['conn_errors']} "
                     f"| {time.monotonic() - t0:.0f}s")

    # -- main --------------------------------------------------------------------------------------
    async def run(self) -> dict:
        t0 = time.monotonic()
        self.main_task = asyncio.current_task()
        conn = self.conn
        dbmod.init_db(conn)
        reset = reset_in_flight(conn)
        cur = conn.execute("INSERT INTO runs(started_at, base_url, args_json, status) VALUES (?,?,?, 'running')",
                           (now_iso(), self.base_url, json.dumps({
                               "days": self.days, "rps": self.rps, "concurrency": self.concurrency,
                               "timeout": self.timeout, "max_attempts": self.max_attempts})))
        conn.commit()
        run_id = cur.lastrowid
        self.writer = Writer(conn, run_id)
        status = "interrupted"
        workers: list[asyncio.Task] = []
        prog = None
        limits = httpx.Limits(max_connections=self.concurrency + 4, max_keepalive_connections=self.concurrency + 4)
        try:
            # progress starts before the list calls so an unreachable server is visible, not silent
            prog = asyncio.create_task(self.progress(lambda: task_counts(conn, self.days), t0))
            async with httpx.AsyncClient(base_url=self.base_url, transport=self.transport, limits=limits,
                                         timeout=self.timeout) as client:
                stores = await self.fetch_list(client, "/v1/stores", "stores")
                keywords = await self.fetch_list(client, "/v1/keywords", "keywords")
                ts = now_iso()
                with conn:
                    conn.executemany(
                        "INSERT INTO stores(store_id, name, city, lat, lng, fetched_at) VALUES (?,?,?,?,?,?) "
                        "ON CONFLICT(store_id) DO UPDATE SET name=excluded.name, city=excluded.city, "
                        "lat=excluded.lat, lng=excluded.lng, fetched_at=excluded.fetched_at",
                        [(s["store_id"], s["name"], s["city"], s.get("lat"), s.get("lng"), ts) for s in stores])
                    conn.executemany(
                        "INSERT INTO keywords(keyword, monthly_searches, fetched_at) VALUES (?,?,?) "
                        "ON CONFLICT(keyword) DO UPDATE SET monthly_searches=excluded.monthly_searches, "
                        "fetched_at=excluded.fetched_at",
                        [(k["keyword"], int(k["monthly_searches"]), ts) for k in keywords])
                    conn.executemany("INSERT OR IGNORE INTO crawl_days(day) VALUES (?)", [(d,) for d in self.days])
                had_tasks = task_counts(conn, self.days)
                seed_tasks(conn, [s["store_id"] for s in stores], [k["keyword"] for k in keywords], self.days)
                c = task_counts(conn, self.days)
                total = sum(c.values())
                if sum(had_tasks.values()) == 0:
                    self.log(f"fresh crawl: {total} page-1 tasks ({len(stores)} stores x {len(keywords)} keywords "
                             f"x {len(self.days)} days)")
                else:
                    self.log(f"resuming: {c.get('done', 0)}/{total} pages done "
                             f"({c.get('gave_up', 0)} gave_up, {reset} in_flight reset to pending)")
                ph = ",".join("?" * len(self.days))
                pending = [tuple(r) for r in conn.execute(
                    f"SELECT store_id, keyword, day, page FROM tasks WHERE status='pending' AND day IN ({ph}) "
                    "ORDER BY day, page, store_id, keyword", self.days)]
                self.outstanding = len(pending)
                for t in pending:
                    self.queue.put_nowait(t)
                if self.outstanding == 0:
                    self.done_evt.set()
                workers = [asyncio.create_task(self.worker(client)) for _ in range(max(1, self.concurrency))]
                stop_wait = asyncio.create_task(self.stop.wait())
                done_wait = asyncio.create_task(self.done_evt.wait())
                await asyncio.wait({stop_wait, done_wait}, return_when=asyncio.FIRST_COMPLETED)
                stop_wait.cancel(); done_wait.cancel()
                status = "finished" if self.done_evt.is_set() and not self.stop.is_set() else "interrupted"
        except (KeyboardInterrupt, asyncio.CancelledError):
            # our own request_stop() cancels this task; anything else re-raises after cleanup
            if self.stop_reason is None:
                raise
            status = "interrupted"
        finally:
            for h in self.timers:
                h.cancel()
            for w in workers:
                w.cancel()
            if prog:
                prog.cancel()
            await asyncio.gather(*workers, *( [prog] if prog else []), return_exceptions=True)
            conn.execute("UPDATE tasks SET status='pending', updated_at=? WHERE status='in_flight'", (now_iso(),))
            conn.execute("UPDATE runs SET status=?, finished_at=? WHERE run_id=?", (status, now_iso(), run_id))
            conn.commit()
            self.interrupted = status != "finished"
        c = task_counts(conn, self.days)
        gave_up_all = [dict(r) for r in conn.execute(
            "SELECT store_id, keyword, day, page, attempts, last_error FROM tasks WHERE status='gave_up' AND day IN (%s) "
            "ORDER BY day, store_id, keyword, page" % ",".join("?" * len(self.days)), self.days)]
        retries_by_error = dict(sorted(self.errors.items()))
        summary = {
            "run_id": run_id, "status": status, "days": [self.days[0], self.days[-1]] if self.days else [],
            "requests": self.stats["requests"], "list_requests": self.stats["list_requests"], "accepted": self.stats["accepted"],
            "retries": self.stats["retries"], "rate_limited_429": self.stats["rate_limited_429"],
            "conn_errors": self.stats["conn_errors"], "errors_by_code": retries_by_error,
            "tasks": dict(c), "tasks_total": sum(c.values()),
            "gave_up_this_run": len(self.gave_up), "gave_up_total": len(gave_up_all),
            "gave_up_by_error": dict(Counter(g["last_error"] for g in gave_up_all)),
            "gave_up_by_day": dict(Counter(g["day"] for g in gave_up_all)),
            "elapsed_s": round(time.monotonic() - t0, 1),
        }
        if self.stop_reason:
            summary["stop_reason"] = self.stop_reason
        if self.crashed is not None:
            summary["crash"] = repr(self.crashed)
        return summary


async def crawl_async(db_path, base_url, days=None, rps=10.0, concurrency=8, timeout=4.0, max_attempts=6,
                      transport=None, log=log_line, install_signals=False, backoff_scale=1.0,
                      max_outage=None) -> dict:
    days = list(days) if days else default_days()
    conn = dbmod.connect(db_path)
    try:
        cr = Crawler(conn, base_url, days, rps, concurrency, timeout, max_attempts, transport=transport, log=log,
                     backoff_scale=backoff_scale, max_outage=max_outage)
        if install_signals:
            loop = asyncio.get_running_loop()

            def _stop(signame):
                log(f"received {signame}: stopping (in-flight requests are discarded; state is consistent)")
                cr.request_stop(signame)
            for sig in (signal.SIGINT, signal.SIGTERM):
                try:
                    loop.add_signal_handler(sig, _stop, sig.name)
                except (NotImplementedError, RuntimeError):
                    pass
        return await cr.run()
    finally:
        conn.close()


def crawl(db_path: str, base_url: str, days: list[str] | None = None, rps: float = 10.0,
          concurrency: int = 8, timeout: float = 4.0, max_attempts: int = 6) -> dict:
    """CONTRACT §4. Crawl (or resume) and return summary counters."""
    return asyncio.run(crawl_async(db_path, base_url, days, rps, concurrency, timeout, max_attempts,
                                   install_signals=True))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m netr.crawl", description="Resumable QuickShelf crawler")
    ap.add_argument("--base-url", default=os.environ.get("QUICKSHELF_URL", "http://127.0.0.1:8765"))
    ap.add_argument("--db", default=dbmod.DEFAULT_DB)
    ap.add_argument("--days", default=None,
                    help="'YYYY-MM-DD..YYYY-MM-DD' or comma list (default: env NETR_DAYS or %s)" % DEFAULT_DAYS)
    ap.add_argument("--rps", type=float, default=10.0)
    ap.add_argument("--concurrency", type=int, default=8)
    ap.add_argument("--timeout", type=float, default=4.0)
    ap.add_argument("--max-attempts", type=int, default=6)
    a = ap.parse_args(argv)
    days = parse_days(a.days) if a.days else default_days()
    summary = crawl(a.db, a.base_url, days, a.rps, a.concurrency, a.timeout, a.max_attempts)
    print("summary: " + json.dumps(summary, indent=1))
    sys.stdout.flush()
    if summary["status"] == "finished":
        return 0
    return EXIT_UNREACHABLE if summary.get("stop_reason") == "server_unreachable" else 130


if __name__ == "__main__":
    sys.exit(main())
