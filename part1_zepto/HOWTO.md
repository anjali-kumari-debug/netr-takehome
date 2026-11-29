# Part 1: Zepto search data (current status)

**Status: not complete. There is no live Zepto CSV yet.** This page says honestly what was tried and why it stopped.

## What I did
- **Probed Zepto's web front.** `https://www.zepto.com/` and its API gateway `https://bff-gateway.zepto.com/` both answer **`HTTP 202` with an empty body** and the header **`x-amzn-waf-action: challenge`**. That is an AWS WAF JavaScript challenge, which only a real browser that runs Zepto's script can pass. A plain HTTP client never reaches the app or its endpoints. (`api.zepto.com` answered `404` from an AWS load balancer, so it isn't the public entry point.)
- **Planned the correct route.** Open zepto.com in a real browser, set each of the 3 delivery addresses, search, and record the app's own network calls: location/serviceability → store id, then search with pagination, plus the headers each call needs. Then write the crawler against those endpoints. The browser session for that discovery wasn't available in this build window.

## What I chose not to do
I did **not** solve, forge or replay the WAF challenge token in code. That includes headless challenge solving and copying the browser's `aws-waf-token` cookie into a script. That would be defeating a bot check, not calling the platform's endpoints. A production crawl of a platform behind a bot wall needs the platform's agreement, or an approach the platform permits.

## What's ready
- [`validate_csv.py`](validate_csv.py) checks a results CSV against the exact format the brief asks for:
  - the 11 columns in order;
  - all 3 localities × 10 keywords present;
  - positions running 1..n for each search;
  - yes/no flags, numeric prices, ISO timestamps.
- The Part 2 crawler shows the design I'd use for a daily Zepto crawl:
  - a resumable task queue, with one transaction per page;
  - a global pause on 429/Retry-After;
  - backoff on errors, and escalating timeouts;
  - an append-only log of every raw response;
  - "200 OK with an empty body" treated as a failure, not as "no results".

## What I couldn't get, and why
| Field | Status |
|---|---|
| Everything | Not collected. The WAF challenge blocks any non-browser client before the app loads, so there were no endpoints to call from code. |
| Units available | Unknown until the search payload is visible. If it exists, it is likely a max-per-cart cap rather than true inventory, and would be labelled as such. |
