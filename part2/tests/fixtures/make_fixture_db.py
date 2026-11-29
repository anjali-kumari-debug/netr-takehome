"""Build a DB that looks exactly like a finished crawl, WITHOUT the network.

Ground truth comes from quickshelf_mock.serp(). Faults are injected the way the real
crawler would record them, so checks/metrics/api/ask can be built and tested before the
crawler exists. It does NOT write cell_status / store_aliases (that is checks.py's job).

Usage: python tests/fixtures/make_fixture_db.py out.db [--variant NAME]
Variants (for generic-detection tests):
  default   the shipped seed (alias S07->S03, Nov 9 depth outage, matcha x Pune empty)
  moved     additionally: on one day two stores echo another store's data (store_id mismatch)
"""
from __future__ import annotations

import importlib.util
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

PART2 = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PART2))
from netr.db import connect, init_db  # noqa: E402


def load_mock():
    spec = importlib.util.spec_from_file_location("quickshelf_mock", PART2 / "quickshelf_mock.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build(out: str, variant: str = "default", max_attempts: int = 6) -> str:
    m = load_mock()
    C = m._C
    p = Path(out)
    if p.exists():
        p.unlink()
    conn = connect(out)
    init_db(conn)
    ts = now()
    conn.executemany("INSERT INTO stores VALUES (?,?,?,?,?,?)", [(s[0], s[1], s[2], s[3], s[4], ts) for s in m.STORES])
    conn.executemany("INSERT INTO keywords VALUES (?,?,?)", [(k, v, ts) for k, v in m.KEYWORDS.items()])
    conn.executemany("INSERT INTO crawl_days VALUES (?)", [(d,) for d in m.DAYS])
    conn.execute("INSERT INTO runs(started_at, finished_at, base_url, args_json, status) VALUES (?,?,?,?,?)",
                 (ts, ts, "fixture://", json.dumps({"variant": variant}), "finished"))
    moved = None
    if variant == "moved":
        moved = {"day": m.DAYS[5], "stores": ["S08", "S09"], "to": "S11"}

    for (sid, *_rest) in m.STORES:
        for kw in m.KEYWORDS:
            for day in m.DAYS:
                echo_store = sid
                src = sid
                if moved and day == moved["day"] and sid in moved["stores"]:
                    echo_store = src = moved["to"]
                rows = m.serp(src, kw, day)
                total = len(rows)
                npages = max(1, math.ceil(total / m.PAGE_SIZE))
                for page in range(1, npages + 1):
                    bad = day == C["bad_day"] and sid in C["bad_stores"] and page > 1
                    if bad:
                        for _ in range(max_attempts):
                            conn.execute("INSERT INTO raw_pages(run_id,store_id,keyword,day,page,http_status,body,error,accepted,latency_ms,fetched_at)"
                                         " VALUES (1,?,?,?,?,502,?,?,0,5,?)",
                                         (sid, kw, day, page, json.dumps({"error": "upstream_unavailable"}), "http_502", ts))
                        conn.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?)",
                                     (sid, kw, day, page, "gave_up", max_attempts, "http_502", ts))
                        continue
                    chunk = rows[(page - 1) * m.PAGE_SIZE: page * m.PAGE_SIZE]
                    body = {"store_id": echo_store, "keyword": kw, "day": day, "page": page, "total": total,
                            "has_next": page * m.PAGE_SIZE < total, "results": chunk}
                    cur = conn.execute("INSERT INTO raw_pages(run_id,store_id,keyword,day,page,http_status,body,error,accepted,latency_ms,fetched_at)"
                                       " VALUES (1,?,?,?,?,200,?,NULL,1,5,?)", (sid, kw, day, page, json.dumps(body), ts))
                    conn.execute("INSERT INTO pages VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                 (sid, kw, day, page, cur.lastrowid, total, int(body["has_next"]), echo_store, kw, day, page, len(chunk), ts))
                    conn.executemany("INSERT INTO serp_rows VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                                     [(sid, kw, day, r["position"], page, r["product_id"], r["title"], r["brand"], r["price"],
                                       r["mrp"], int(r["in_stock"]), int(r["sponsored"])) for r in chunk])
                    conn.execute("INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?)", (sid, kw, day, page, "done", 0, None, ts))
    conn.commit()
    conn.close()
    return out


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else str(PART2 / "data" / "fixture.db")
    variant = sys.argv[sys.argv.index("--variant") + 1] if "--variant" in sys.argv else "default"
    print(build(out, variant))
