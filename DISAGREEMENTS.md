# Where we disagreed with the AI's work

Each entry happened in the chat logs (`chat-logs/`). The **Caught by** column says who noticed it:
- **me**: the candidate;
- **reviewer**: a second-opinion model I had review the plan and the code;
- **lead**: the orchestrating Claude session, checking its sub-agents' output;
- **sub-agent**: a parallel coding agent checking the contract it was given.

> **TODO (candidate):** confirm each row you stand behind, and add your own disagreements below before sending.

| # | What the AI produced | What was wrong | What we did instead | Caught by |
|---|---|---|---|---|
| 1 | A "deep research report" written before the build. It assumed Netr was a vision-screening company (FastAPI, PyTorch, HIPAA, Grad-CAM). | It was the wrong domain entirely; the report admits it never opened the brief. | The brief is the source of truth. I kept only the report's general advice (phased build, tests count as "done"). | me + lead |
| 2 | The first plan defined "since when" as "share moves > 15pp from the **Nov 1–10 baseline**". | Those dates came from reading the mock's hidden config. The rule was tuned to the known answer and would not work on any other seed. | A generic change point: the earliest day after which every day differs from the mean of the earlier days by more than T, with at least 3 days before and 3 days after. No dates in product code. A variant-seed test checks this. | reviewer |
| 3 | Stock alert = "out of stock on the latest 2 days". | `in_stock` is seen once per search result, not once per store. The same SKU shows up under several keywords, and each has its own 8% random OOS. A 2-day rule would raise about 2 false alerts a day. A SKU that wasn't measured was also being counted as in stock. | Per store and day, a SKU counts as OOS only if every observation says OOS. Unmeasured or unseen means "unknown", never "in stock". The SKU must be OOS for **3** days in a row. The test checks the alert set is *exactly* {P001 at Whitefield, P001 at Jayanagar}. | reviewer |
| 4 | Losses fell back to "latest vs prior-7 average" when no change point was found. | One store has 6 organic first-screen slots, so a single slot is a 16.7pp move. Pune energy bar showed −12.9pp of pure noise. | Losses require a sustained change point. Store rows appear only as drill-down under a city loss. | reviewer |
| 5 | The same 10pp change-point threshold for organic and sponsored share. | Sponsored share has only 2 slots per cell. Random ad rotation produced fake "Grainly / Cocobloom took ads" moves. | T = 10pp for organic and 20pp for sponsored, justified by slot count rather than by the answer. The oracle now finds only the 3 real Brawn moves. | lead (oracle sweep) |
| 6 | The crawler treated "connection refused" as a pause, with no limit. | A full test crawl sat for 23 minutes waiting on a mock server that had died. | An outage budget: after `NETR_MAX_OUTAGE` seconds unreachable (default 120), the crawler saves progress, marks the run interrupted, tells you to re-run, and exits 2. | lead |
| 7 | The ask-box's Anthropic call turned on a beta fallback feature, strict tools and an effort setting by default, none of them tested against the live API (no key here). | If a grader's account or SDK rejects any of them, every question would fail. | On an HTTP 400 the call drops to the plain, long-stable request shape once and stays there. A unit test covers it. | lead |
| 8 | `claude -p --bare` for the local eval provider. | It logged the CLI out ("Not logged in"). Without isolation, my personal global CLAUDE.md also leaked into the model's prompt. | `--safe-mode --strict-mcp-config --tools "" --no-session-persistence`, run from an empty temp directory. | sub-agent |
| 9 | The sample brief I hand-wrote for the frontend had cell counts that didn't add up (1710 + 55 + 70 ≠ 1848), and it said Brawn went "20% → 100%" on energy bar when the baseline is 19%. | The numbers were written by hand, not computed. | The metrics agent tested against the oracle, not the sample, and flagged both. The sample is now used only for layout. | sub-agent |

_Your own entries:_
