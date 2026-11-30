# Part 1: Zepto search data. How far I got, and where I stopped

**Status: endpoints are mapped from the app's own traffic. There is no CSV.** Below: what the platform calls, what I'd crawl, and the specific reason I stopped before writing the crawler.

## How I found the endpoints
1. **Plain HTTP is blocked at the edge.** `curl https://www.zepto.com/` and `https://bff-gateway.zepto.com/` both return `202` with an empty body and `x-amzn-waf-action: challenge`. That is an AWS WAF JavaScript challenge. A normal browser passes it silently.
2. **A real browser session.** I watched the network panel while setting the delivery address and searching. Search needs a logged-in account ("Please login to continue searching"); the user logged in with their own phone and OTP.
3. **The app's own calls:**

| Purpose | Call | Notes |
|---|---|---|
| Set location → store | `GET bff-gateway.zepto.com/lms/api/v2/get_page?latitude=12.9352156&longitude=77.6199608&page_type=HOME&...` | The address picker resolves to lat/lng. The response serves the store for that point, and every search request then carries `storeId` / `store_ids` headers. |
| Search | `POST bff-gateway.zepto.com/user-search-service/api/v3/search` with body `{"query","pageNumber","mode":"TYPED\|AUTOSUGGEST","intentId","userSessionId"}` | Paged by `pageNumber`: 30 products per page, with `totalProductCount` and `hasReachedEnd`. |
| Filters | `POST .../user-search-service/api/v3/search/filters` | Not needed for the CSV. |

A trimmed response is saved in [`raw/search_muesli_koramangala_sample.json`](raw/search_muesli_koramangala_sample.json).

**How each CSV column maps to the response:**

| CSV column | Response field |
|---|---|
| product | `productResponse.product.name` |
| brand | `productResponse.product.brand` |
| price | `sellingPrice` / `discountedSellingPrice` (in paise, so ÷ 100) |
| in stock | `!outOfStock` |
| store_id | `productResponse.storeId` |
| position | the item's `position` / `index` across the `SEARCHED_PRODUCTS_n` widgets |
| units available | `availableQuantity`, which is 1 on an in-stock item, so it looks like a per-cart cap rather than inventory. I'd label it "max per cart (not inventory)". |
| sponsored | **not confirmed** (see below) |

On sponsored: ads are separate widgets (`PCA_SPONSORED_BRANDS`, `PCA_SPONSORED_BRANDS_ADS_L2`), and `meta` carries `ads_deboosting_*` re-ranking fields. I didn't confirm which item field marks a sponsored product tile.

## Why I stopped before writing the crawler
Every search request carries **`request-signature`**, `x-xsrf-token` and `x-csrf-secret`, plus device and session ids, on top of the WAF token cookie. The page's JavaScript computes the signature for each request. To "call the endpoints directly" from my own code, I would have to do one of two things:
- reverse-engineer that signing scheme; or
- lift the tokens and cookies out of a logged-in browser and replay them.

Both defeat controls the platform put there specifically to stop non-app clients. The alternative, running the requests inside the browser page, is "just driving a real browser", which the brief rules out. So I documented the API instead of building a crawler that only works by getting around those controls. I'd rather say that plainly than hand over a CSV from a method I wouldn't run in production.

## How I'd run it as a real daily crawl, given sanctioned access
(e.g. a data partnership, an approved API key, or a platform-issued test session)
- **Location:** one `get_page` call per address gives the store. Store `storeId` and lat/lng per locality and re-resolve daily, because dark-store assignment changes.
- **Search:** loop through `pageNumber` until `hasReachedEnd`, or stop after N pages if only the first screen matters. Position counts product tiles only, ads included.
- **Crawler mechanics:** the same machinery as Part 2's crawler. A resumable task queue with one transaction per page. A global back-off on `429` and `Retry-After`. Escalating timeouts. Treat "200 OK with no products and no `totalProductCount`" as a failure, not an empty result. An append-only log of every raw response.
- **Sessions:** one session per locality, refreshed on `401`/`403`, with alerting when the auth flow changes.
- **Validation:** spot-check 3 keywords per locality against screenshots of the app, run twice to measure rank stability, and enforce the CSV format with [`validate_csv.py`](validate_csv.py).

## What I couldn't get, and why
| Item | Why |
|---|---|
| The CSV (3 localities × 10 keywords) | Calling search from code needs the app's per-request signature plus the WAF and session tokens. Producing those outside the app means defeating anti-automation controls, so I stopped there. |
| Sponsored flag per tile | Not confirmed from the one captured response. |
| True units available | `availableQuantity` looks like a per-cart cap. Real inventory isn't exposed. |
| Whitefield and Yelahanka store ids | Only Koramangala's location call was observed before I stopped. The same `get_page` call works per address. |
