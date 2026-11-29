#!/usr/bin/env python3
"""Kill the crawler at random moments, restart it, let it finish, then prove the DB is right.

    python scripts/chaos_restart.py --kills 3 --port 8765 --db data/chaos.db --days 2026-11-08..2026-11-09 --fresh

1. Starts QuickShelf on --port unless one is already healthy there (--variant picks a mutated mock;
   only possible when this script starts it).
2. Runs `python -m netr.crawl --base-url ... --db ... --days ...` and SIGKILLs it after a seeded random
   delay (--min-delay..--max-delay s), --kills times, restarting each time. Then lets it finish.
3. Verifies, against ground truth computed from the mock's own code (test side only):
   (a) every task is done or gave_up, and the task set is exactly what the data implies
   (b) every accepted page equals quickshelf_mock.serp() for that (store, keyword, day, page)
   (c) nothing done before a kill was fetched again (exactly 1 accepted raw page per done task, and no
       raw_pages attempt after the kill for any task already done at that kill)
   (d) gave_up tasks are exactly the genuinely unfetchable ones (from the mock's hidden config)
   (e) how many 429s the crawler drew (informational)
Prints a PASS/FAIL report; exit code 0 only on PASS.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import random
import re
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

PART2 = Path(__file__).resolve().parents[1]
RESUME_RE = re.compile(r"resuming\D*(\d+)\s*/\s*(\d+)", re.I)


def load_variant_module():
    spec = importlib.util.spec_from_file_location("netr_variant_mock", PART2 / "tests" / "variant_mock.py")
    vm = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(vm)
    return vm


def expand_days(spec: str | None) -> list[str] | None:
    """'A..B' -> [A, ..., B]; 'A,B' -> [A, B]; 'A' -> [A]; None -> None."""
    if not spec:
        return None
    if ".." in spec:
        a, b = (date.fromisoformat(x.strip()) for x in spec.split(".."))
        return [(a + timedelta(n)).isoformat() for n in range((b - a).days + 1)]
    return [d.strip() for d in spec.split(",") if d.strip()]


# ---------------------------------------------------------------- verification

@dataclass
class Check:
    name: str
    ok: bool | None          # None = informational
    detail: str = ""
    examples: list = field(default_factory=list)


@dataclass
class Snapshot:
    """DB state right after a kill."""
    kill: int
    done: set
    max_raw_id: int
    total_tasks: int


def _connect(db_path: str) -> sqlite3.Connection:
    # Plain RW connection: mode=ro on a WAL db whose writer was SIGKILLed can fail to open.
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def snapshot(db_path: str, kill: int) -> Snapshot:
    conn = _connect(db_path)
    try:
        try:
            done = {tuple(r) for r in conn.execute(
                "SELECT store_id, keyword, day, page FROM tasks WHERE status='done'")}
            mx = conn.execute("SELECT COALESCE(MAX(id), 0) FROM raw_pages").fetchone()[0]
            n = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        except sqlite3.OperationalError:  # killed before the schema existed
            done, mx, n = set(), 0, 0
        return Snapshot(kill, done, mx, n)
    finally:
        conn.close()


def _row_tuple(r):
    return (int(r["position"]), r["product_id"], r["brand"], float(r["price"]), float(r["mrp"]),
            int(bool(r["in_stock"])), int(bool(r["sponsored"])), r["title"])


def verify(db_path: str, m, vm, days: list[str] | None = None, snapshots: list[Snapshot] = (),
           health_before: dict | None = None, health_after: dict | None = None) -> list[Check]:
    """Compare a finished crawl DB with ground truth from mock module `m` (vm = variant_mock helpers)."""
    out: list[Check] = []
    conn = _connect(db_path)
    try:
        db_days = [r[0] for r in conn.execute("SELECT day FROM crawl_days ORDER BY day")]
        if days is None:
            days = db_days
        out.append(Check("crawl_days matches requested days", db_days == sorted(days),
                         "db=%s requested=%s" % (_short(db_days), _short(sorted(days)))))

        db_stores = {r[0] for r in conn.execute("SELECT store_id FROM stores")}
        mock_stores = set(vm.store_ids(m))
        db_kws = {r[0] for r in conn.execute("SELECT keyword FROM keywords")}
        out.append(Check("stores/keywords discovered from the API",
                         db_stores == mock_stores and db_kws == set(m.KEYWORDS),
                         "stores %d/%d, keywords %d/%d" % (len(db_stores & mock_stores), len(mock_stores),
                                                           len(db_kws & set(m.KEYWORDS)), len(m.KEYWORDS)),
                         sorted(db_stores ^ mock_stores) + sorted(db_kws ^ set(m.KEYWORDS))))

        tasks = {(r["store_id"], r["keyword"], r["day"], r["page"]): r["status"] for r in conn.execute(
            "SELECT store_id, keyword, day, page, status FROM tasks")}

        # Ground truth for every cell of the requested scope.
        gt, expected_tasks, unfetch = {}, set(), set()
        for s in sorted(mock_stores):
            for kw in m.KEYWORDS:
                for d in days:
                    rows = vm.ground_truth(m, s, kw, d)
                    gt[(s, kw, d)] = rows
                    for p in range(1, vm.expected_pages(m, s, kw, d) + 1):
                        expected_tasks.add((s, kw, d, p))
                        if vm.unfetchable(m, s, kw, d, p):
                            unfetch.add((s, kw, d, p))

        # (a) terminal states + task set
        open_ = sorted(k for k, st in tasks.items() if st not in ("done", "gave_up"))
        out.append(Check("(a) every task is done or gave_up", not open_ and bool(tasks),
                         "%d tasks, %d not terminal" % (len(tasks), len(open_)),
                         ["%s=%s" % (k, tasks[k]) for k in open_[:5]]))
        missing = sorted(expected_tasks - set(tasks))
        extra = sorted(set(tasks) - expected_tasks)
        out.append(Check("(a) task set == pages implied by the data", not missing and not extra,
                         "expected %d, got %d, missing %d, unexpected %d" % (len(expected_tasks), len(tasks),
                                                                          len(missing), len(extra)),
                         [("missing",) + k for k in missing[:3]] + [("unexpected",) + k for k in extra[:3]]))

        # (b) accepted pages == ground truth
        pages = {(r["store_id"], r["keyword"], r["day"], r["page"]): r for r in conn.execute("SELECT * FROM pages")}
        rows_by_page: dict = {}
        for r in conn.execute("SELECT * FROM serp_rows ORDER BY store_id, keyword, day, position"):
            rows_by_page.setdefault((r["store_id"], r["keyword"], r["day"], r["page"]), []).append(_row_tuple(r))
        done = {k for k, st in tasks.items() if st == "done"}
        bad = []
        for k in sorted(done):
            s, kw, d, p = k
            truth = gt.get((s, kw, d))
            if truth is None:
                continue  # out of scope; reported as unexpected task above
            want = [_row_tuple(r) for r in truth[(p - 1) * m.PAGE_SIZE: p * m.PAGE_SIZE]]
            got = rows_by_page.get(k, [])
            pg = pages.get(k)
            if pg is None:
                bad.append((k, "done but no pages row"))
            elif pg["total"] != len(truth):
                bad.append((k, "total %s != %d" % (pg["total"], len(truth))))
            elif pg["n_results"] != len(want):
                bad.append((k, "n_results %s != %d" % (pg["n_results"], len(want))))
            elif got != want:
                diff = next((i for i, (a, b) in enumerate(zip(got, want)) if a != b), min(len(got), len(want)))
                bad.append((k, "rows differ at #%d: got %s want %s" % (
                    diff, got[diff] if diff < len(got) else None, want[diff] if diff < len(want) else None)))
        orphan_pages = sorted(set(pages) - done)
        orphan_rows = sorted(set(rows_by_page) - done)
        out.append(Check("(b) every done page == quickshelf_mock.serp() ground truth",
                         not bad and not orphan_pages and not orphan_rows and bool(done),
                         "%d done pages compared, %d wrong, %d pages / %d row-groups without a done task" % (
                             len(done), len(bad), len(orphan_pages), len(orphan_rows)),
                         bad[:5] + [("orphan", k) for k in (orphan_pages + orphan_rows)[:3]]))

        # (c) no re-fetch
        acc = {}
        for r in conn.execute("SELECT store_id, keyword, day, page, COUNT(*) n FROM raw_pages WHERE accepted=1 "
                              "GROUP BY 1,2,3,4"):
            acc[(r[0], r[1], r[2], r[3])] = r[4]
        wrong_acc = sorted((k, acc.get(k, 0)) for k in done if acc.get(k, 0) != 1)
        acc_not_done = sorted(k for k in acc if k not in done)
        out.append(Check("(c) exactly one accepted raw page per done task", not wrong_acc and not acc_not_done,
                         "%d done tasks with != 1 accepted fetch, %d accepted fetches for tasks not done" % (
                             len(wrong_acc), len(acc_not_done)),
                         wrong_acc[:5] + [("accepted-but-not-done",) + k for k in acc_not_done[:3]]))
        if snapshots:
            refetched = []
            for snap in snapshots:
                if not snap.done:
                    continue
                for r in conn.execute("SELECT id, store_id, keyword, day, page FROM raw_pages WHERE id > ?",
                                      (snap.max_raw_id,)):
                    k = (r[1], r[2], r[3], r[4])
                    if k in snap.done:
                        refetched.append(("kill %d" % snap.kill,) + k)
            out.append(Check("(c) nothing done before a kill was fetched again", not refetched,
                             "%d attempts after a kill on already-done tasks (done at kills: %s)" % (
                                 len(refetched), ", ".join(str(len(s.done)) for s in snapshots)),
                             refetched[:5]))

        # (d) gave_up exactly the unfetchable ones
        gave_up = {k for k, st in tasks.items() if st == "gave_up"}
        wrongly_gave_up = sorted(gave_up - unfetch)
        fetched_impossible = sorted(unfetch & done)
        not_given_up = sorted(unfetch - gave_up - done)
        out.append(Check("(d) gave_up == genuinely unfetchable tasks",
                         not wrongly_gave_up and not fetched_impossible and not not_given_up,
                         "gave_up %d, unfetchable %d; %d gave up on fetchable, %d unfetchable not given up" % (
                             len(gave_up), len(unfetch), len(wrongly_gave_up), len(not_given_up) + len(fetched_impossible)),
                         [("gave_up_but_fetchable",) + k for k in wrongly_gave_up[:5]]
                         + [("unfetchable_not_gave_up",) + k for k in (not_given_up + fetched_impossible)[:3]]))

        # (e) rate limiting
        if health_after:
            hb = (health_before or {}).get("stats", {})
            ha = health_after.get("stats", {})
            req = ha.get("requests", 0) - hb.get("requests", 0)
            r429 = ha.get("429", 0) - hb.get("429", 0)
            out.append(Check("(e) 429s drawn from the mock", None,
                             "%d of %d requests (%.1f%%)" % (r429, req, 100.0 * r429 / req if req else 0.0)))
        runs = [dict(r) for r in conn.execute("SELECT run_id, status FROM runs ORDER BY run_id")]
        out.append(Check("runs recorded", None, "%d runs: %s" % (len(runs), ", ".join(
            "%s:%s" % (r["run_id"], r["status"]) for r in runs))))
    finally:
        conn.close()
    return out


def _short(xs):
    return "%s..%s (%d)" % (xs[0], xs[-1], len(xs)) if xs else "[]"


def report(checks: list[Check], title: str = "chaos verification") -> bool:
    ok = all(c.ok is not False for c in checks)
    print("\n==== %s ====" % title)
    for c in checks:
        tag = "INFO" if c.ok is None else ("PASS" if c.ok else "FAIL")
        print("[%s] %s: %s" % (tag, c.name, c.detail))
        if c.ok is False:
            for e in c.examples:
                print("        e.g. %s" % (e,))
    print("==== %s ====" % ("PASS" if ok else "FAIL"))
    return ok


# ---------------------------------------------------------------- orchestration

def get_health(base: str) -> dict | None:
    try:
        with urlopen(base + "/health", timeout=1.5) as r:
            return json.loads(r.read())
    except (URLError, OSError, ValueError):
        return None


def start_mock(port: int, variant: str, logdir: Path) -> subprocess.Popen:
    if variant == "default":
        cmd = [sys.executable, str(PART2 / "quickshelf_mock.py"), "--port", str(port)]
    else:
        cmd = [sys.executable, str(PART2 / "tests" / "variant_mock.py"), "--variant", variant, "--port", str(port)]
    log = open(logdir / "mock.log", "w")
    proc = subprocess.Popen(cmd, cwd=str(PART2), stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
    base = "http://127.0.0.1:%d" % port
    for _ in range(150):
        if proc.poll() is not None:
            raise SystemExit("mock exited with %s, see %s" % (proc.returncode, logdir / "mock.log"))
        if get_health(base):
            return proc
        time.sleep(0.1)
    raise SystemExit("mock did not become healthy on port %d" % port)


def crawler_cmd(args) -> list[str]:
    base = shlex.split(args.crawler_cmd) if args.crawler_cmd else [sys.executable, "-m", "netr.crawl"]
    cmd = base + ["--base-url", args.base_url, "--db", args.db]
    if args.days:
        cmd += ["--days", args.days]
    if args.rps is not None:
        cmd += ["--rps", str(args.rps)]
    if args.concurrency is not None:
        cmd += ["--concurrency", str(args.concurrency)]
    return cmd


def run_once(cmd, logpath: Path, kill_after: float | None, env) -> tuple[bool, int | None, float]:
    """Run the crawler; SIGKILL its process group after `kill_after` s if still alive.
    Returns (killed, returncode, seconds)."""
    t0 = time.monotonic()
    with open(logpath, "w") as log:
        proc = subprocess.Popen(cmd, cwd=str(PART2), stdout=log, stderr=subprocess.STDOUT, env=env,
                                start_new_session=True)
        try:
            proc.wait(timeout=kill_after)
            return False, proc.returncode, time.monotonic() - t0
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            return True, None, time.monotonic() - t0
        except BaseException:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
            raise


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--kills", type=int, default=3)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--db", default=str(PART2 / "data" / "chaos.db"))
    ap.add_argument("--days", default="2026-11-08..2026-11-09", help="A..B (passed to the crawler as-is)")
    ap.add_argument("--variant", default="default", help="mock variant (only when this script starts the mock)")
    ap.add_argument("--seed", type=int, default=20261109)
    ap.add_argument("--min-delay", type=float, default=2.0)
    ap.add_argument("--max-delay", type=float, default=20.0)
    ap.add_argument("--rps", type=float, default=None)
    ap.add_argument("--concurrency", type=int, default=None)
    ap.add_argument("--fresh", action="store_true", help="delete --db (and -wal/-shm) first")
    ap.add_argument("--finish-timeout", type=float, default=1800.0)
    ap.add_argument("--crawler-cmd", default=None, help="override, e.g. 'python other_crawler.py'")
    ap.add_argument("--logdir", default=None)
    args = ap.parse_args(argv)
    args.base_url = "http://127.0.0.1:%d" % args.port
    args.db = str(Path(args.db).resolve())
    days = expand_days(args.days)

    logdir = Path(args.logdir or Path(args.db).parent / "chaos_logs")
    logdir.mkdir(parents=True, exist_ok=True)
    if args.fresh:
        for suf in ("", "-wal", "-shm"):
            Path(args.db + suf).unlink(missing_ok=True)

    vm = load_variant_module()
    mock_proc = None
    hb = get_health(args.base_url)
    if hb is None:
        mock_proc = start_mock(args.port, args.variant, logdir)
        hb = get_health(args.base_url)
        print("started mock[%s] on %s" % (args.variant, args.base_url))
    else:
        print("using mock already running on %s (assumed variant: %s)" % (args.base_url, args.variant))
    m = vm.load(args.variant)

    env = dict(os.environ, PYTHONUNBUFFERED="1")
    env["PYTHONPATH"] = str(PART2) + os.pathsep + env.get("PYTHONPATH", "")
    cmd = crawler_cmd(args)
    print("crawler: %s" % " ".join(shlex.quote(c) for c in cmd))
    rng = random.Random(args.seed)
    snaps: list[Snapshot] = []
    logs: list[Path] = []
    checks: list[Check] = []
    try:
        finished_early, rc = False, None
        for i in range(1, args.kills + 1):
            delay = rng.uniform(args.min_delay, args.max_delay)
            lp = logdir / ("run%d.log" % i)
            logs.append(lp)
            killed, rc, secs = run_once(cmd, lp, delay, env)
            if not killed:
                print("run %d: crawler exited by itself (rc=%s) after %.1fs, before kill at %.1fs" % (i, rc, secs, delay))
                finished_early = True
                break
            snap = snapshot(args.db, i)
            snaps.append(snap)
            print("run %d: SIGKILL after %.1fs; done tasks at kill: %d / %d known" % (
                i, secs, len(snap.done), snap.total_tasks))
        if not finished_early:
            lp = logdir / ("run%d.log" % (args.kills + 1))
            logs.append(lp)
            killed, rc, secs = run_once(cmd, lp, args.finish_timeout, env)
            print("final run: %s after %.1fs" % ("TIMED OUT, killed" if killed else "exited rc=%s" % rc, secs))
        checks.append(Check("crawler exited 0 on its final run", rc == 0, "rc=%s" % rc))
        landed = len(snaps)
        checks.append(Check("kills landed", landed > 0 or args.kills == 0,
                            "%d/%d (a kill that lands after the crawl finished proves nothing)" % (landed, args.kills)))
        # "resuming: N/M" lines on every restart
        resumes = []
        for idx, lp in enumerate(logs[1:], start=2):
            txt = lp.read_text(errors="replace")
            mm = RESUME_RE.search(txt)
            resumes.append((idx, mm.group(0) if mm else None))
        for idx, line in resumes:
            prev = snaps[idx - 2] if idx - 2 < len(snaps) else None
            print("run %d: %s%s" % (idx, line or "(no 'resuming: N/M' line)",
                                    "  [done at previous kill: %d]" % len(prev.done) if prev else ""))
        checks.append(Check("restarts announced 'resuming: N/M'", None if not resumes else all(l for _, l in resumes),
                            "%d/%d restarts" % (sum(1 for _, l in resumes if l), len(resumes))))
        ha = get_health(args.base_url)
        checks += verify(args.db, m, vm, days, snaps, hb, ha)
    finally:
        if mock_proc is not None:
            os.killpg(mock_proc.pid, signal.SIGTERM)
            try:
                mock_proc.wait(5)
            except subprocess.TimeoutExpired:
                os.killpg(mock_proc.pid, signal.SIGKILL)
    ok = report(checks, "chaos: %d kills, days %s, variant %s, db %s" % (args.kills, args.days, args.variant, args.db))
    print("logs: %s" % logdir)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
