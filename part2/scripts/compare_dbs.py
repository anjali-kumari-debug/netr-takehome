#!/usr/bin/env python3
"""Compare the DATA of two crawls (e.g. a clean run vs a chaos-killed run).

    python scripts/compare_dbs.py A.db B.db [--max-diffs 10]

Compares serp_rows (all columns), pages (content columns; not raw_page_id / fetched_at, which
legitimately differ) and tasks (key + status; not attempts / timestamps). Exit 0 iff identical.
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

TABLES = {
    "serp_rows": (["store_id", "keyword", "day", "position"],
                  ["page", "product_id", "title", "brand", "price", "mrp", "in_stock", "sponsored"]),
    "pages": (["store_id", "keyword", "day", "page"],
              ["total", "has_next", "echo_store_id", "echo_keyword", "echo_day", "echo_page", "n_results"]),
    "tasks": (["store_id", "keyword", "day", "page"], ["status"]),
}


def load(db: str, table: str) -> dict:
    key, cols = TABLES[table]
    conn = sqlite3.connect(db)
    try:
        q = "SELECT %s FROM %s" % (", ".join(key + cols), table)
        return {tuple(r[:len(key)]): tuple(r[len(key):]) for r in conn.execute(q)}
    finally:
        conn.close()


def diff_table(a_db: str, b_db: str, table: str) -> dict:
    a, b = load(a_db, table), load(b_db, table)
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    changed = sorted(k for k in set(a) & set(b) if a[k] != b[k])
    return {"table": table, "n_a": len(a), "n_b": len(b), "only_a": only_a, "only_b": only_b,
            "changed": [(k, a[k], b[k]) for k in changed]}


def compare(a_db: str, b_db: str) -> list[dict]:
    return [diff_table(a_db, b_db, t) for t in TABLES]


def identical(diffs: list[dict]) -> bool:
    return all(not d["only_a"] and not d["only_b"] and not d["changed"] for d in diffs)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("a")
    ap.add_argument("b")
    ap.add_argument("--max-diffs", type=int, default=10)
    args = ap.parse_args(argv)
    for db in (args.a, args.b):
        if not Path(db).is_file():
            print("no such database: %s" % db, file=sys.stderr)
            return 2
    diffs = compare(args.a, args.b)
    cols = {t: TABLES[t][1] for t in TABLES}
    for d in diffs:
        same = not d["only_a"] and not d["only_b"] and not d["changed"]
        print("%-9s A=%d B=%d  %s" % (d["table"], d["n_a"], d["n_b"], "identical" if same else
              "only in A: %d, only in B: %d, changed: %d" % (len(d["only_a"]), len(d["only_b"]), len(d["changed"]))))
        n = args.max_diffs
        for k in d["only_a"][:n]:
            print("    - only in A: %s" % (k,))
        for k in d["only_b"][:n]:
            print("    + only in B: %s" % (k,))
        for k, va, vb in d["changed"][:n]:
            delta = ", ".join("%s: %r -> %r" % (c, x, y) for c, x, y in zip(cols[d["table"]], va, vb) if x != y)
            print("    ~ %s: %s" % (k, delta))
    ok = identical(diffs)
    print("IDENTICAL" if ok else "DIFFERENT")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
