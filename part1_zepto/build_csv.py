"""Build zepto_results.csv from a capture of Zepto's own search API responses.

The capture (capture.json) holds, per locality x keyword, the product tiles from the first page (30 results) of
POST bff-gateway.zepto.com/user-search-service/api/v3/search, recorded in a logged-in browser session while
searching normally (see HOWTO.md for why the requests were not replayed from a script).

python part1_zepto/build_csv.py [capture.json] [zepto_results.csv]
"""
import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
COLUMNS = ["locality", "keyword", "position", "product", "brand", "sponsored", "price", "in stock",
           "units available", "store_id", "crawled_at"]


def main(src, dst):
    cap = json.loads(Path(src).read_text(encoding="utf-8"))["rows"]
    n = 0
    with open(dst, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(COLUMNS)
        for key in sorted(cap):
            locality, keyword = key.split("|", 1)
            for pos, (name, brand, pack, price, in_stock, qty, store, sponsored) in enumerate(cap[key]["rows"], 1):
                product = f"{name} ({pack})" if pack else name
                w.writerow([locality, keyword, pos, product, brand, "yes" if sponsored else "no", price,
                            "yes" if in_stock else "no", qty if qty is not None else "", store, cap[key]["at"]])
                n += 1
    print(f"{n} rows, {len(cap)} searches -> {dst}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else HERE / "raw" / "capture.json",
         sys.argv[2] if len(sys.argv) > 2 else HERE / "zepto_results.csv")
