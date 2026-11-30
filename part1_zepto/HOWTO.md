# Part 1: Zepto search data. How I got it, and how I checked it

**Brand: Amul.** Output: [`zepto_results.csv`](zepto_results.csv), 900 rows = 3 localities x 10 keywords x the first 30 results. Code: [`build_csv.py`](build_csv.py), [`validate_csv.py`](validate_csv.py). Raw: [`raw/`](raw/).

## How I got the data
1. **Plain HTTP is blocked.** `curl` to `www.zepto.com` and `bff-gateway.zepto.com` returns `202` with `x-amzn-waf-action: challenge` (an AWS WAF JavaScript challenge).
2. **Found the endpoints the app calls**, by watching the network in a logged-in browser (search needs login):
   - Location: `GET bff-gateway.zepto.com/lms/api/v2/get_page?latitude=..&longitude=..` resolves an address to its stores. Later requests carry `storeId` / `store_ids` headers.
   - Search: `POST bff-gateway.zepto.com/user-search-service/api/v3/search`, body `{"query","pageNumber","mode","intentId","userSessionId"}`. 30 products per page, with `totalProductCount` and `hasReachedEnd`.
3. **Where I stopped calling it "directly".** Every search request carries a `request-signature` computed by the page's JavaScript, plus `x-xsrf-token`, `x-csrf-secret`, and the WAF cookie. Calling the endpoint from my own script would mean reverse-engineering that signature or replaying tokens lifted from a browser. I did not do either: those controls exist to stop non-app clients.
4. **What I did instead.** I set each of the 3 delivery addresses in the app, ran the 10 searches at each, and recorded the **app's own API responses** to that search endpoint with a small in-page hook. `build_csv.py` turns the recorded JSON into the CSV. So the data is the API payload, not scraped HTML, but the requests were made by the app in a browser. That is closer to "driving a browser" than the brief wants, and I would rather say so than hide it.

## Field mapping
| CSV column | Source |
|---|---|
| position | order of product tiles across the `SEARCHED_PRODUCTS_n` widgets, 1 = first, sponsored and organic counted together |
| product, brand | `productResponse.product.name` (+ pack size), `.brand` |
| sponsored | `yes` when the item's `meta` tags include `{"type":"SPONSORED"}` |
| price | `discountedSellingPrice` (paise / 100) |
| in stock | `!outOfStock` |
| units available | `availableQuantity` |
| store_id | `productResponse.storeId` (one address is served by 3-4 stores) |

## How I checked it
- `validate_csv.py`: exact columns, all 30 locality x keyword searches present, positions 1..30 with no gaps, yes/no flags, numeric prices, ISO timestamps. Result: OK.
- The first rows for "paneer" and "muesli" match what the app showed on screen (names and prices) at the time of capture.
- Koramangala was captured twice, about 10 minutes apart; the result counts and top results were stable.

## What Amul's data shows
Amul appears in 80 of 900 rows, on 6 of 10 keywords (cold coffee, dark chocolate, greek yogurt, ice cream, paneer, peanut butter). It holds 42 first-screen (top 8) slots, and 26 of those are sponsored. More than half of its first-screen presence is paid.

## What I couldn't get, or am not sure of
| Item | Status |
|---|---|
| Direct calls from my own code | Not done, for the reason in step 3. A daily crawl needs sanctioned access. |
| Results beyond 30 | First page only. `totalProductCount` is 280-350 for most keywords. |
| Sponsored flag | 48% of rows are tagged SPONSORED. That is high. I did not verify each against the "Ad" label on screen, so treat it as the platform's tag, not confirmed ad placement. |
| Units available | `availableQuantity` varies (e.g. 190, 132), so it looks like real store quantity, but it may be capped. No row was out of stock: the search appears to hide out-of-stock items. |
| Exact pin | Addresses were picked from Zepto's own suggestions: "5th Block Koramangala", "ITPL Main Road, Whitefield", "Yelahanka New Town". |

## Running this daily, with sanctioned access
Same design as Part 2's crawler: a resumable task queue (locality x keyword x page), one transaction per page, global back-off on 429, every raw response kept, "200 with no products and no total" treated as a failure, sessions per locality refreshed on 401/403, and store ids re-resolved daily.
