# Feature: Phase 4 chaos, security & financial audit

## Goal
Prove under hostile usage that (a) end-of-day accounting is exact, (b) no API
route answers 500 or leaks internals for bad input, (c) an impatient / offline
waiter can never create a duplicate order, kitchen ticket or charge.

## Test scope (`tests/test_04_chaos_audit.py`)
1. **Full shift** – 50 mixed orders (dine-in, takeaway, add-ons, appended rounds,
   partial voids, cancellations, % / fixed discounts, cash + KPay/MMQR splits,
   mid-shift menu edits). `paid totals == payments - change == every report`,
   no negative stock, no orphans, `integrity_check` + `foreign_key_check` clean.
   There is **no table-transfer feature** in the product; a test pins that fact.
2. **Impatient waiter (Playwright, 390x844 + 1440x900)** – triple click within
   150 ms on Submit / Confirm Payment, reload / Back mid-flow, Wi-Fi drop and
   recovery (`set_offline`), lost-response retry, stored-XSS rendering.
3. **API fuzz + security** – OpenAPI-driven hostile payloads on every route
   (root, waiter, anonymous); SQLi / JWT tampering / traversal / upload probes.

## Product changes this audit requires (contract-first)
| # | Finding | Contract change |
|---|---------|-----------------|
| 1 | 422 error reporter crashed (500) on lone surrogates and deeply nested JSON | none (same 422 shape) |
| 2 | Lone surrogate inside a JSON column was stored, then every read of the row answered 500 | JSON bodies with an unpaired `\uD800`-style escape -> `422` |
| 3 | Ids beyond 64-bit (`/orders/99999999999999999999`) and out-of-range numbers reached SQLite -> 500 | path ids > 19 digits -> `404`; `OverflowError` -> `422` |
| 4 | `PUT /menu-items/{id}` with `track_stock/stock_qty/sort_order = null` -> 500 | `422` |
| 5 | A submit whose response was lost (Wi-Fi) and was re-tapped created a **second order + second kitchen tickets + double stock use** | `OrderSubmitRequest.client_request_id` (optional, <= 64 chars). Same key + same payload + same user replays the first result (`200`, no new order). Same key, different payload -> `409`. |

## Edge cases / rules
* `client_request_id` is optional: old clients behave exactly as before.
* Replay never touches stock, tables, kitchen tickets or totals.
* Keys are kept 7 days, then pruned.
* The key is scoped per user; another user sending the same key gets a normal submit.
