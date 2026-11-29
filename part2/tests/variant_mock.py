#!/usr/bin/env python3
"""Launch QuickShelf with a mutated hidden config, and expose variant-aware ground truth.

quickshelf_mock.py is never modified: it is loaded via importlib into a FRESH, unregistered
module object, its hidden config (`_C`) and the bindings taken from `_C` at import time
(ALIAS, STORES) are mutated, and then its own handler is served. Product code must detect every
variant generically, without being told which one is running.

Usage: python tests/variant_mock.py --variant moved --port 8773

Variants
  default  the shipped seed, unchanged
  moved    on 2026-11-06, S08 and S09 serve (and echo) S11's results        -> those cells `suspect`
  alias2   new store S13 "Baner 2" (Pune, S10's coordinates) serves S10's data -> alias S13->S10
  badday2  depth outage moves to 2026-11-03 for Pune stores S08, S09, S12   -> `first_screen_only`
  empty2   "oats" x Pune is a legitimately empty search (in addition to matcha) -> `empty`

Test-side only (never imported by netr/): `ground_truth`, `expected_status`, `unfetchable`.
"""
from __future__ import annotations

import argparse
import importlib.util
import itertools
import math
from pathlib import Path

PART2 = Path(__file__).resolve().parents[1]
MOCK_PATH = PART2 / "quickshelf_mock.py"
FS = 8

VARIANTS = ("default", "moved", "alias2", "badday2", "empty2")

# Day subsets that exercise each variant (used by tests and documented for manual runs).
VARIANT_DAYS = {
    "default": ["2026-11-08", "2026-11-09"],
    "moved": ["2026-11-06"],
    "alias2": ["2026-11-01", "2026-11-02", "2026-11-03"],
    "badday2": ["2026-11-03"],
    "empty2": ["2026-11-01"],
}

_counter = itertools.count()


def _fresh_module():
    name = "quickshelf_mock_variant_%d" % next(_counter)
    spec = importlib.util.spec_from_file_location(name, MOCK_PATH)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)  # NOT registered in sys.modules: mutations can't leak elsewhere
    return m


def apply(m, variant: str):
    """Mutate a freshly loaded mock module in place according to `variant`."""
    C = m._C
    if variant in (None, "", "default"):
        pass
    elif variant == "moved":
        C["moved"] = {"day": "2026-11-06", "stores": ["S08", "S09"], "to": "S11"}
    elif variant == "alias2":
        s10 = next(s for s in m.STORES if s[0] == "S10")
        s13 = ("S13", "Baner 2", s10[2], s10[3], s10[4])
        m.STORES.append(s13)
        C["stores"].append(list(s13))
        C["alias"]["S13"] = "S10"          # same dict object as m.ALIAS
        assert m.ALIAS is C["alias"]
    elif variant == "badday2":
        C["bad_day"] = "2026-11-03"
        C["bad_stores"] = ["S08", "S09", "S12"]
    elif variant == "empty2":
        C["empty"].append(["oats", "Pune"])  # must be a list: mock tests `[kw, city] in _C["empty"]`
    else:
        raise ValueError("unknown variant %r (choose from %s)" % (variant, ", ".join(VARIANTS)))
    m.VARIANT = variant or "default"
    return m


def load(variant: str | None = "default"):
    """A fresh mock module with `variant` applied. Each call returns an independent object."""
    return apply(_fresh_module(), variant or "default")


# ---------------------------------------------------------------- ground truth (test side)

def source_store(m, store, day):
    """Which store's data the server actually returns (and echoes) for a request."""
    mv = m._C.get("moved") or {}
    if mv and day == mv["day"] and store in mv["stores"]:
        return mv["to"]
    return store


def ground_truth(m, store, keyword, day):
    """Full ranked list the server returns for a request to (store, keyword, day)."""
    return m.serp(source_store(m, store, day), keyword, day)


def expected_pages(m, store, keyword, day):
    return max(1, math.ceil(len(ground_truth(m, store, keyword, day)) / m.PAGE_SIZE))


def unfetchable(m, store, keyword, day, page):
    """True iff the server will NEVER return an acceptable response for this task."""
    C = m._C
    return day == C["bad_day"] and store in C["bad_stores"] and page > 1


def expected_status(m, store, keyword, day):
    """CONTRACT §1 status of a cell, derived from the (variant) hidden config."""
    if source_store(m, store, day) != store:
        return "suspect"
    rows = ground_truth(m, store, keyword, day)
    if not rows:
        return "empty"
    if any(unfetchable(m, store, keyword, day, p) for p in range(2, expected_pages(m, store, keyword, day) + 1)):
        return "first_screen_only"
    return "complete"


def expected_aliases(m):
    return dict(m._C["alias"])


def store_ids(m):
    return [s[0] for s in m.STORES]


# ---------------------------------------------------------------- server

def serve(variant: str, port: int, host: str = "127.0.0.1"):
    m = load(variant)
    print("QuickShelf[%s] on http://%s:%d" % (m.VARIANT, host, port), flush=True)
    srv = m.ThreadingHTTPServer((host, port), m.H)  # H resolves globals in the mutated module
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--variant", default="default", choices=VARIANTS)
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    serve(a.variant, a.port)


if __name__ == "__main__":
    main()
