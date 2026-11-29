"""Validate the Part 1 CSV against the brief's required format.

python part1_zepto/validate_csv.py [part1_zepto/zepto_results.csv]
Checks: exact columns in order, 3 localities x 10 keywords present, positions contiguous from 1 per
(locality, keyword), sponsored in {yes,no}, in stock in {yes,no}, numeric price, store_id present,
crawled_at ISO-8601. Exit 1 on any failure.
"""
import csv
import sys
from collections import defaultdict
from datetime import datetime

COLUMNS = ["locality", "keyword", "position", "product", "brand", "sponsored", "price", "in stock",
           "units available", "store_id", "crawled_at"]
LOCALITIES = {"Koramangala 5th Block, 560095", "Whitefield (ITPL Main Road), 560066", "Yelahanka New Town, 560064"}
KEYWORDS = {"protein bar", "peanut butter", "greek yogurt", "cold coffee", "energy drink", "dark chocolate",
            "muesli", "ice cream", "chips", "paneer"}


def main(path):
    errs = []
    with open(path, newline="", encoding="utf-8") as f:
        r = csv.DictReader(f)
        if r.fieldnames != COLUMNS:
            errs.append(f"columns {r.fieldnames} != {COLUMNS}")
        rows = list(r)
    pos = defaultdict(list)
    for i, row in enumerate(rows, 2):
        pos[(row["locality"], row["keyword"])].append(int(row["position"]))
        if row["sponsored"] not in ("yes", "no"):
            errs.append(f"line {i}: sponsored={row['sponsored']!r}")
        if row["in stock"] not in ("yes", "no"):
            errs.append(f"line {i}: in stock={row['in stock']!r}")
        try:
            float(row["price"])
        except ValueError:
            errs.append(f"line {i}: price={row['price']!r}")
        if not row["store_id"]:
            errs.append(f"line {i}: empty store_id")
        try:
            datetime.fromisoformat(row["crawled_at"].replace("Z", "+00:00"))
        except ValueError:
            errs.append(f"line {i}: crawled_at={row['crawled_at']!r}")
    seen_loc = {l for l, _ in pos}
    seen_kw = {k for _, k in pos}
    if seen_loc != LOCALITIES:
        errs.append(f"localities missing: {LOCALITIES - seen_loc}")
    if seen_kw != KEYWORDS:
        errs.append(f"keywords missing: {KEYWORDS - seen_kw}")
    for key, ps in pos.items():
        if sorted(ps) != list(range(1, len(ps) + 1)):
            errs.append(f"{key}: positions not 1..n")
    print(f"{len(rows)} rows, {len(pos)} locality x keyword searches")
    for e in errs[:50]:
        print("FAIL", e)
    print("OK" if not errs else f"{len(errs)} problems")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "part1_zepto/zepto_results.csv"))
