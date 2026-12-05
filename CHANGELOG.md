# Changelog

## 2026-12-05 — Cashier receipt: submenu name-only (no duplicate prices)

### Fixed
- **Cashier receipt modifier lines (`services/printing/receipt.py`):** Printed submenu/add-on lines now show name (+ qty when > 1) only — e.g. `+ ပဲကြော်` — because the parent item line amount already includes topping money. Repeating submenu prices looked like a double charge to customers. Counter checkout pane and kitchen slips already used name-only; receipts now match. Money math / Grand Total unchanged.

## 2026-12-03 — Master pre-deployment verification audit & `/order-history` race guard

### Summary
Executed an exhaustive 8-domain pre-deployment audit across authentication/RBAC, menu stock & concurrency, order lifecycle & integer Kyat rounding, financial reconciliation, Playwright mobile/desktop live sync & XSS, virtual printing & retry queue, chaos/rush-hour load concurrency, and WAL-safe backup/restore (`1,282 passed, 0 failed`; `pos.db` untouched).

### Fixed
- **Order History rapid-switch / stale-fetch guard (`static/order-history.js`):** Added `historyRequestSeq` inside `loadHistory(opts)` so rapid switching between `Orders` and `Vouchers` or changing filters discards out-of-order responses cleanly instead of overwriting newer UI state, and stopped silent background refreshes from wiping `voucherOrdersCache` until the winning response renders.

### Added
- **Integrated Master Pre-Deployment Audit suite (`tests/test_master_pre_deploy_audit.py`):** Covers isolated verification across Domains 1–8 against temporary SQLite databases with `PRINTER_BACKEND=file`, including `60`-order shift reconciliation (`177,970.00` Ks, `0.00` drift), `stock=2` `asyncio.Barrier` concurrency, headless Playwright mobile/desktop live WebSocket sync, `/order-history` async race simulation, stored XSS escaping, failed-print retry, and `scripts/backup_db.py` backup/restore verification.

## 2026-12-03 — Production readiness hardening (B1–B6), integer Kyat rounding, & quick wins

### Summary
Closed all 6 production-readiness blockers (`B1`–`B6`) from `specs/production-readiness-report-2026-12-03.md`, standardized backend and checkout money math on integer Kyat `ROUND_HALF_UP` rounding (`0.00` reconciliation drift), blocked unpaid `completed` status transitions, and disabled public API docs in production (`specs/feature-prod-readiness-hardening/`).

### Added
- **B2 — Safe SQLite online backup & restore (`scripts/backup_db.py`):** WAL-safe `sqlite3.Connection.backup()` script with `PRAGMA integrity_check == "ok"` verification, timestamped filenames, configurable `--backup-dir` / `POS_BACKUP_DIR`, automatic pruning of backups older than `--keep-days` / 30 days, and verified `--restore` flow. Added Windows Task Scheduler daily backup setup and restore instructions to `README.md`.
- **B4 — Login brute-force lockout (`services/login_throttle.py`, `routers/auth.py`, `static/pin-login.js`):** Server-side 5-attempt / 300-second lockout returning `429 Too Many Requests` with `Retry-After` on `/api/auth/login-pin` (per client IP) and `/api/auth/login` (per client IP + normalized username), resetting immediately on valid login or expiry.
- **Integer Kyat helper (`services/money.py`):** Exact `Decimal` helpers (`round_kyat`, `percent_of_kyat`, `subtract_kyat`, `add_kyat`) avoiding binary float representation drift before `ROUND_HALF_UP`.
- **Automated tests (`tests/test_prod_readiness_hardening.py`):** 11 tests verifying B2 backup/prune/restore/corrupt-backup rejection, B3 CWD-independent DB path and closed `/setup`, B4 PIN & password `429` lockouts + reset, B6 `PRAGMA synchronous=FULL`, integer Kyat `ROUND_HALF_UP` zero-drift reporting, unpaid `completed` block, and production docs toggle.

### Changed
- **B1 — Python 3.13 standardization (`README.md`, `FULL_DOCUMENTATION_EN.md`, `specs/tech-stack.md`, `.env.example`):** Updated Python requirement to `3.13`, documented production startup without `--reload` (`POS_ENV=production`), and removed misleading relative `.env` `DATABASE_URL`.
- **B3 & B6 — App-root DB path & power-loss durability (`database.py`, `auth.py`):** Anchored `.env` and default/relative SQLite paths to `APP_ROOT` (`Path(__file__).resolve().parent`) rather than `os.getcwd()`, while preserving explicit caller `DATABASE_URL`/`POS_DB_PATH` overrides. Switched SQLite `PRAGMA synchronous` from `NORMAL` to `FULL` (keeping `journal_mode=WAL` and `busy_timeout=8000`).
- **B5 — Exact pinned dependencies (`requirements.txt`, `requirements-windows.txt`):** Pinned all 13 direct and 24 transitive runtime/test packages to exact `==` versions matching Python 3.13.5 (with platform markers for `colorama` and `uvloop`, and `pywin32==312` in `requirements-windows.txt`).
- **Integer Kyat rounding & quick wins (`routers/orders.py`, `routers/reports.py`, `routers/analytics.py`, `services/order_history.py`, `services/payment_totals.py`, `static/waiter.js`, `static/counter.js`, `main.py`):** Applied whole-Kyat `ROUND_HALF_UP` across order line items, cancellations, checkout discounts, table-settle split allocations, payment breakdowns, and reports; rejected `PUT /api/orders/{order_id}/status` with `status="completed"` on unpaid orders (`400`); disabled `/docs`, `/redoc`, and `/openapi.json` when `POS_ENV=production` or `POS_DISABLE_DOCS=1`.

### Verified
- Full suite on Python 3.13.5 (`venv/bin/python -m pytest tests/ -v --timeout=240`): **1278 passed, 0 failed**.
- Phase 5 (`test_05_load_concurrency.py`) under `PRAGMA synchronous=FULL`: `0` errors across `287` rush-hour requests, `drift=0.00`, `integrity_check=ok`, `foreign_key_violations=0`; p95 latencies: `order_submit=393.87 ms`, `order_checkout=404.90 ms`, `reports_sales=377.89 ms`, `reports_daily_sales=394.94 ms`, `ws_fanout http=27.19 ms`.
- Repo `pos.db` verified completely untouched (`SHA-256: e3fdfecefc3cd2cb2c506ecd626f87af78e02f303c6994db53755398c1ed8370`).

## 2026-12-03 — Phase 5 load, concurrency & SQLite durability hardening

### Summary
Added Phase 5 load/concurrency verification (`tests/test_05_load_concurrency.py`, spec `specs/feature-load-concurrency-qa/`) against an isolated ephemeral Uvicorn server and fixed three real concurrency/latency bottlenecks uncovered under 20-client rush-hour load and stock contention. No API contract or schema changes.

### Fixed
- **SQLite `QueuePool` starvation & event-loop `BEGIN IMMEDIATE` deadlock:** File SQLite in `database.py` now uses `NullPool` (setting `PRAGMA busy_timeout=8000` before `PRAGMA journal_mode=WAL` check) so concurrent HTTP requests and background print workers never exhaust a 15-connection pool. Added `begin_immediate_async` in `services/sqlite_lock.py` and immediate rollback guards in `routers/orders.py` (`create_order`, `submit_order`, `checkout_order`, `checkout_orders_by_table`) and `services/printing/print_jobs.py` (`execute_print_job`) so `400/404` rejections (such as stock exhaustion) release write locks immediately and lock retries yield to the event loop instead of blocking it.
- **Stale WAL snapshot 5 s stall in receipt wait & background print jobs:** `services/printing/print_jobs.py` (`wait_for_job_terminal`, `enqueue_print_jobs`, `execute_print_job`), `services/printing/service.py` (`_dispatch_payload`), and `services/printing/health.py` (`check_routes_health_async`) now release read transactions before `await` / worker sleeps and poll terminal receipt status cleanly at 10 ms instead of re-reading a frozen WAL snapshot for 5 s.
- **Stalled WebSocket fan-out blocking broadcasts & HTTP:** `websocket_manager.py` (`ConnectionManager.broadcast`) now snapshots targets under `_lock`, broadcasts concurrently with a bounded `0.25 s` per-client timeout, and evicts dead/stalled connections cleanly without stalling healthy screens or order/checkout handlers.
- **Atomic conditional stock update & DDL skip:** `services/menu_stock.py` (`apply_submit_stock`) now performs a conditional SQL `UPDATE ... WHERE stock_qty >= qty` and `services/schema_repair.py` (`drop_legacy_one_active_order_indexes`) queries `sqlite_master` read-only first before running `DROP INDEX IF EXISTS`.

### Added (tests)
- `tests/test_05_load_concurrency.py` (5): 20-client rush-hour shift simulation (`15` waiters + `3` cashiers + `2` report pollers), `10`-waiter simultaneous `stock=2` race, `10`-client WebSocket fan-out with mid-burst disconnects and stalled-client eviction, and post-load `PRAGMA integrity_check` / `foreign_key_check` / cent-exact financial reconciliation.

## 2026-12-03 — Voucher history View Details

Daily Order History → View = Vouchers now has the same **View Details** button as the Orders view, including after Cashier, Discount, or Order # / voucher search. The modal uses the existing paid daily-history payload for that day and those filters. A shared table voucher lists every Order # on it. No API or money change.

## 2026-12-02 — No-printer test round: offline checkout, upgrade, sync, fresh install

### Summary
Ran every check from the plan that does not need a physical printer. No product behaviour changed. Spec notes: `specs/qa-next-test-plan-2026-12-02.md` §7.

### Added (tests)
- `tests/test_offline_order_flow.py` — with the internet blocked, a waiter submits and a cashier checks out through the real screens; the order is `paid`, gets a voucher, and the file backend writes a receipt.
- `tests/test_schema_upgrade.py` — an older database (columns removed, legacy one-order-per-table and unique-voucher indexes) opens on the current server with the paid total, voucher and menu defaults intact.
- `tests/test_device_and_sync.py` — a second screen updates on its own when an order is taken; admin screens in Myanmar fit a 390px phone; the waiter screen survives 20 network drops.
- `tests/test_fresh_install.py` — empty database, root seed, first login, and proof the repo `pos.db` is not touched.
- Image upload was checked and is not part of the current UI. No screen uploads or displays a menu photo, and Admin save clears `image_url`. The old API endpoints stay for compatibility. No upload test was kept.

### Verified (already covered, re-checked)
- Printer failure after payment keeps the order paid and returns a warning, for both single checkout and table settle (`tests/test_cashier_receipt_printing.py`).
- Wi-Fi drop mid-order and the Myanmar midnight boundary are covered by `tests/test_04_chaos_audit.py`, `tests/test_myanmar_midnight_boundary.py` and `tests/test_myanmar_ledger_day.py`.

### Not run
- Real USB/LAN printers — no printer on the dev machine; check on the deployed computer.

## 2026-12-02 — Offline-safe UI assets, Myanmar dictionary parity, coverage tooling

### Summary
A no-internet audit (LAN up, internet blocked) showed every page depends on `cdn.tailwindcss.com` and the dashboards on `cdn.jsdelivr.net`. Without them the UI rendered as plain unstyled HTML with every `.hidden` modal/panel visible and no charts — silently, with no JS error. Specs: `specs/feature-offline-assets/`, `specs/feature-i18n-parity/`; plan and evidence: `specs/qa-next-test-plan-2026-12-02.md`.

### Fixed
- **UI unusable when the shop loses internet.** Tailwind (Play CDN build 3.4.17) and Chart.js (4.6.2) are now served from `static/vendor/` (pinned, with SHA-256 checksums in `static/vendor/MANIFEST.txt`) and all 10 HTML pages reference the local files. No markup, API or schema change.
- **22 UI texts showed English on Myanmar screens** (`sold_out`, `tax`, `test_print`, `network_offline`, `ws_reconnecting`, ...). Myanmar text added. `cancel_item_confirm` (used by the cashier cancel-item dialog but defined nowhere) is now defined in both languages. **Owner: please read the 23 new Myanmar strings once and adjust wording to shop terms.**

### Added (tests / tooling)
- `tests/test_offline_assets.py` (15): no external `<script>`/`<link>` in `static/`, vendor files pinned + served + revalidated, and a real-browser run per page (login, pin-login, setup, waiter, table dashboard, counter root + cashier, account, order history) with every non-local request blocked: Tailwind loaded, zero visible `.hidden` elements, Chart.js on dashboards, no attempted internet request.
- `tests/test_i18n_parity.py` (6): every `en` key has Myanmar text, no `my`-only keys, every key used by pages is defined, no duplicate keys, no blank/English-copy values.
- `requirements-dev.txt` (`pytest-cov`, `pytest-timeout`, `playwright`) and `.coveragerc`; coverage output is git-ignored. Run: `pytest tests --timeout=240 --cov`.

### Verified
- Full suite: **1255 passed**, no timeouts (per-test limit 240 s), ~17 min including browser tests. Total line+branch coverage **90 %** (7038 statements). Both new test files fail on the previous code (22 missing keys; external CDN references) and pass now.
- Lowest-covered areas (candidates for the next tests): table-settle error branches in `checkout_orders_by_table`, receipt-print-failure warning after payment (single and table checkout), voucher-clash retry exhaustion, startup migrations in `main.py` `lifespan` / `_ensure_order_items_cancelled_status_constraint`, `services/schema_repair.py`, printer-settings migrations, `routers/users.py` / `routers/setup.py` error branches.

### Notes
- Not changed: Tailwind still compiles in the browser (Play CDN build). A pre-built CSS file would be faster and smaller but needs a build step; deferred.
- Security items from the plan (PIN lockout, unauthenticated `/ws`, default JWT secret, upload limits) wait for owner decisions.

## 2026-12-02 — Phase 4 chaos, security & financial audit + 7 fixes

### Summary
New `tests/test_04_chaos_audit.py`: (1) a deterministic **50-order chaotic shift** (dine-in, takeaway, add-ons, appended rounds, partial voids, cancellations, % / fixed discounts, cash + KPay/MMQR splits, mid-shift menu price/name edits, oversell attempts) reconciled to the cent against an independent Decimal model and every report, with `PRAGMA integrity_check` / `foreign_key_check`; (2) **OpenAPI-driven fuzzing** of every route (~100 routes x root / waiter / anonymous x hostile bodies, queries, paths, uploads); (3) security probes (SQLi, JWT forgery, traversal, upload, anonymous sweep); (4) **Playwright "impatient waiter"** (390x844 + 1440x900): rage-click submit / pay, two cashiers paying the same bill, reload / Back mid-flow, Wi-Fi drop during submit / payment / WebSocket, lost-response retry, stored XSS across every screen. Isolated temp SQLite per test; printers mocked. Spec: `specs/feature-chaos-audit-qa/`. Reconciliation artefact: `test_artifacts/phase4_shift_reconciliation.json`.

### Fixed (found by the suite)
- **Duplicate order on retry after a lost response** — a submit that reached the server but whose answer was lost (Wi-Fi) created a *second* order, second kitchen tickets and double stock use when the waiter tapped again. New optional `client_request_id` on `POST /orders/submit` (same key + payload replays the first result; different payload `409`); `waiter.js` keeps one key per cart until a submit succeeds. Table `submit_requests` is created automatically.
- **"Connection lost — reconnecting…" banner stuck forever** after a short Wi-Fi blip (the socket survived, so `onopen` never cleared it). Waiter and Counter now clear it and resync on the browser `online` event.
- **500 on lone surrogates / deeply nested JSON** — the 422 error reporter itself crashed. Echoed input is now sanitised and bounded.
- **Poisoned rows** — an unpaired surrogate inside `modifiers_config` was stored, after which every read of that item answered 500. Such bodies are now refused with `422`.
- **500 on out-of-range numbers** — ids beyond 64 bit in a path (`404`) or body (`422`) no longer reach SQLite.
- **500 on `null` stock fields** in `PUT /menu-items/{id}` (`track_stock`, `stock_qty`, `sort_order`) → `422`.
- **Waiter menu card broke on a long unbroken name** (typical for Burmese): the "+" button was pushed out of the card and covered by its neighbour; the name now wraps.

### Verified (no defect)
- 50-order shift: paid totals == payments minus change == every report, zero drift; vouchers gap-free; no negative stock; no orphans; SQLite checks clean.
- Rage-clicks (3 taps / 100 ms, even with the button's `disabled` stripped) send one request; concurrent checkouts charge once; stored XSS is escaped on every screen.
- There is no table-transfer feature in the product (pinned by a test).

### Notes
- `POST /api/upload` has no size limit and does not check file content (extension allow-list only) — not changed.

## 2026-12-02 — Phase 3 printing pipeline QA suite + 3 printer fixes

### Summary
New `tests/test_03_printer_artifacts.py` (50 tests): station routing (kitchen / bar / counter), delta-only slips, ESC/POS byte validity, offline-printer resilience, event-loop responsiveness. Only the last hardware hop is mocked (`socket.create_connection`, `win32print`); the real builders, Burmese shaper, Pillow rasteriser and ESC/POS generators run. Each test uses its own `tmp_path` SQLite file. Preview PNG + TXT artifacts are decoded from the bytes sent to the mock printer and written to `test_artifacts/receipt_previews/` (git-ignored). Spec: `specs/feature-printer-artifacts-qa/`.

### Fixed (found by the suite)
- **Event loop frozen by an unplugged printer** — order submit probed each kitchen/bar printer with a blocking TCP connect inside an `async` endpoint; every request and WebSocket stalled for the connect timeout (0.85 s measured with two routes, more on a real LAN). Probes now run in parallel worker threads (`check_routes_health_async`).
- **Event loop frozen while printing a long receipt** — Burmese shaping + raster encoding ran on the loop (0.47 s for a tall receipt). It now runs in a worker thread, and the GS v 0 band encoder uses `Image.tobytes()` instead of a per-pixel Python loop (byte-identical, verified against the old encoder).
- **Long lines clipped at the paper edge** — a long Burmese dish name (or name + 7-digit price) was drawn past the right edge and cut off. Lines are now wrapped at syllable / space boundaries with a hanging indent; no Burmese syllable is split and no character is lost.

### Notes
- No API or schema change.
- Pinned, not changed: there is no separate "void ticket" (cancelling a line prints nothing); no service-charge concept exists; receipt money has no thousands separators (`1250000.00`).

## 2026-12-02 — Phase 2 frontend click / sync QA suite + 5 UI fixes

### Summary
New `tests/test_02_ui_click_sync.py` (38 tests, Desktop 1440x900 + Mobile 390x844, real Chromium): clickability + overlay sweep (never `force=True`), dead-button audit after re-render, stuck-disabled recovery (500/400/abort), no-reload reactivity with DB parity, and a two-client WebSocket sync test. Isolated temp SQLite; `win32print` + LAN 9100 mocked in the server launcher; any `console.error` / `pageerror` / asset 4xx-5xx / `NaN` / `undefined` / `[object Object]` / raw i18n key fails the test. Spec: `specs/feature-ui-click-sync-qa/`.

### Fixed (found by the suite)
- **Raw i18n keys on screen** (`walk_in_takeaway`, `tax`, `total_discount`, `test_print`, …): `t(key, fallback)` now honours the fallback, markup text is kept as the default, 22 missing English entries added.
- **Menu table unusable on a phone** — sticky Serial/Name/Actions columns covered Stock **Save** and Status; sticky now only from 768 px.
- **Waiter stock wrong after submit** — the local stock "mirror" double-counted because the server broadcast beats the HTTP response (3 − 2 showed 0 / Out of stock); the server value is used instead.
- **Stale "Table details" modal** after the bill was paid/voided elsewhere (404 from `active-by-table` was thrown; also removed the console 404 and the false error toast after voiding the last line).
- **Typed Stock / Serial value lost** when a live re-render hit the Menu table, so Save sent the old number; unsaved edits and focus now survive re-render.

### Notes
- No backend, schema or API change. Not in the codebase: table transfer.
- By design (asserted): a waiter has no cancel button on a submitted order.

## 2026-12-02 — Phase 1 backend core QA suite + 3 money/RBAC hardening fixes

### Summary
New `tests/test_01_backend_core.py` (73 tests): auth/RBAC, order lifecycle + snapshot integrity, paid-order lock, money precision, stock. Every test runs on its own `tmp_path` SQLite file; `win32print` and LAN (port 9100) printing are mocked; a module guard asserts no repo `.db` file changes. Spec: `specs/feature-backend-core-qa/`.

### Fixed (found by the suite)
- **Paid-order lock hole** — `PUT /api/orders/{id}/status` could re-open or void a **paid** bill (lines were stamped cancelled). Now `400` for any status change on a `paid`/`completed`/`cancelled` order.
- **Settlement back door** — a **waiter** could mark any order `paid` through the same endpoint (no money, no voucher). `paid` is now refused (`400`, use checkout) and `completed` needs a checkout role (waiter `403`).
- **> 100 % checkout discount** — `discount_type=percentage` with `discount_value=150` paid the bill at 0. Now `422` (schema validator, same rule as menu items).

### Notes
- Pinned, not changed: cancel after submit does **not** restock (`feature-menu-stock` non-goal); `promoted-by-waiter` / `by-order-staff` stay waiter self-only (`feature-waiter-incentives`).
- Not in the codebase: logout endpoint, table transfer/merge-tables endpoint, service charge, append-to-open **dine-in** order.

## 2026-12-02 — Cashier + Account can review Order / Voucher / Cancelled history; filter per cashier

### Summary
Shop request: cashiers and the accountant must be able to look back at order, voucher and cancelled history, and filter it per cashier. Spec: `specs/feature-history-access/` (decisions D1–D6 recorded there).

### Changed
- **Roles** — `ORDER_HISTORY_ROLES` = root, admin, cashier, **account**. Cashier may now open **Cancelled** (full + partial) and **Paid + Cancelled** (was 403, admin/root only). Account is read-only and bounded to the existing 90-day lookback on list, vouchers and export (`400` + `ACCOUNT_ACCESS_DENIED_DETAIL` beyond it). Waiter stays `403`.
- **Per-cashier filter** — `cashier_id` on `GET /api/orders/daily-history`, `/daily-vouchers`, `/daily-history/export`: checkout cashier for paid/vouchers, user who voided a line for cancelled, union for `all`. Applied in SQL so counts, totals and Excel agree.
- **New** `GET /api/orders/history-cashiers` (+ `HistoryCashierOption` schema) for the dropdown: live cashiers plus anyone who checked out or voided something.
- **UI** — `/order-history`: Cashier dropdown (orders + vouchers + export, kept across live refresh), Status filter for every role, Account date picker `min`, Account Home → `/account`; "Order History" nav link now also for Account.
- Docs/specs aligned: `docs/user-roles.md`, `specs/api-reference.md`, `feature-order-cancellation`, `feature-daily-order-history`, `feature-account-reports`.

### Tests
- `tests/test_history_access.py` (14): cashier sees cancelled/all/export, account within/beyond 90 days (boundary day OK), waiter 403, account cannot cancel, filter for paid/vouchers/cancelled/all/unknown id/discount/export, dropdown contents.
- `tests/test_history_access_e2e.py` (2, real browser): cashier filters by cashier and loads cancelled without error; account reaches history from its page, filters, is limited to 90 days, Home → `/account`.
- `tests/test_cancelled_order_history.py` — old "cashier gets 403 on cancelled" assertion replaced (cashier 200, waiter 403).
- Mutation checks: removing the filter fails 8 tests; removing the account lookback fails 2.
- `tests/test_cross_feature_regression.py` — same stale cashier-403 assertion updated. `tests/test_integrity.py` — seed paid order now carries `voucher_date` (the daily summary counts by ledger day; the test only passed thanks to rows left by other tests).
- Full suite: 924 passed.

## 2026-12-02 — Fix: kitchen slip printed the table id instead of the table name

### Summary
A table named `Office` (the 32nd table, `tables.id = 32`) printed `Table: 32` on the kitchen slip while the cashier receipt correctly printed `Office`. Cause: the slip header used the legacy integer `orders.table_number` (`int(name)` else `tables.id`). Spec: `feature-kitchen-printing` FR-6a / validation section N.

### Changed
- `routers/orders.py` — new `_table_print_label(table)`; kitchen print meta uses the configured table name (same text as the receipt). `Order.table_number` and the WebSocket payload keep the legacy int (no contract change).
- `tests/test_kitchen_table_label.py` (5 new): per_item and combined modes with names `Office`, `31A`, `05`, `Table 7`; the exact shop case; id-equals-another-table's-number must not leak; slip header equals the real receipt label.
- `tests/test_mixed_takeaway_kitchen_slip.py` — loose `or "Table:" in text` assertion tightened (it had masked this bug).
- Verified: reverting the fix fails 4 of the 5 new tests; full suite 908 passed.

## 2026-12-02 — Menu Management: stacked, full-width tables with one-line row actions

### Summary
Feedback #90: Categories and Menu Items sat side by side in a narrow page, and each item's Promote / Edit / Disable / Delete buttons wrapped into a tall column, so rows were tall and finding an item took long. Spec: `feature-menu-category-navigation` FR-CN5. Layout only; no API/schema change.

### Changed
- `counter.html` — Categories section above Menu Items (`#menu-lists-stack`), each full width; the page container (`#counter-container`) drops its `max-w-5xl` cap while the Menu tab is open (`.counter-wide`), other tabs unchanged
- `counter.js` — `showPanel` toggles `counter-wide`; row actions are `flex-nowrap` with non-shrinking buttons, so every item row is single-line height (Serial + Name stay frozen left, Actions pinned right on narrow screens)
- Cashier's Menu view gets the full-width table too
- `tests/test_menu_layout_e2e.py` (2, 1440×900 real browser): categories above items, items ≥ 1000 px and as wide as categories, all four buttons on one y-line, row height ≤ 64 px, narrow layout on other tabs, cashier full width. The old HTML fails it.

## 2026-12-02 — Fix: Admin Dashboard tabs unclickable on devices with stale cached HTML

### Summary
Reported: Dashboard tabs could not be clicked. Reproduced: a device that kept an **old cached `counter.html`** (without the new `/myanmar-day.js` tag) loaded the **new `counter.js`**, which threw `Cannot read properties of undefined (reading 'todayIso')` at start-up and stopped the whole script, so no tab handler was bound. Current HTML + current JS (also against a copy of the dev database, as admin) was fine. Spec: `feature-live-sync` LS-5. No API/schema change.

### Fixed
- `counter.js`, `order-history.js`, `account.js` — `ensureHelpers()` fetches a missing/outdated `myanmar-day.js` (and optional `resync.js` / `live-refresh.js`) synchronously instead of crashing.
- `tests/test_admin_dashboard_tabs_e2e.py` (5): admin main tabs + Dashboard sub-tabs clickable and error-free; old cached HTML without helpers; old `myanmar-day.js` copy; old Order History HTML. Disabling the loader makes 3 of them fail.
- Ops note: one hard refresh per device still clears the stale HTML itself; the page now works either way.

## 2026-12-02 — Live sync & time correctness (reconnect resync, Dashboard sub-tabs, Myanmar times, fresh JS)

### Summary
Audit of "time problems" and "screen did not update after an action" found four gaps. Spec: `specs/feature-live-sync/`. No API/schema change.

### Fixed
- **Times on screen were wrong on non-UTC devices.** The API sends naive UTC (`2026-12-02T03:00:00`); the browser parsed it as device-local time. `myanmarDay.formatDateTime()` now treats it as UTC and shows Myanmar time (UTC+06:30). Used by Order History (Time column + detail modal) and Audit Logs.
- **Events missed while offline/asleep were lost.** Counter, Waiter and Table Dashboard now resync (tables/orders/takeaways, Waiter menu + categories, Dashboard) after a WebSocket **re-connect** and when the tab becomes visible after ≥ 5 s hidden; a socket that died in the background reconnects immediately (`static/resync.js`, shared). Duplicate sockets are prevented.
- **Counter Dashboard sub-tabs (History / Reports / Insights / Staff / Incentives) never refreshed.** Paid/cancelled events, Myanmar midnight, focus and resync now mark them stale and reload the open one (inputs kept; Staff/Incentives default dates are applied only on first open). At midnight date inputs still holding the previous default advance; custom ranges stay.
- **Stale JS after deploys.** HTML/JS/CSS now send `Cache-Control: no-cache` (ETag → 304); without it browsers applied heuristic freshness and shop devices could run old `counter.js`/`waiter.js` for hours or days.

### Tests
- `tests/test_live_sync_e2e.py` (12): silent-WebSocket mock reproduces missed events — waiter/counter/table-dashboard reconnect resync, foreground resync (and no storm on a short blip), Reports sub-tab live + stale-when-closed, Staff range preserved, midnight date advance, Order History time in UTC / Yangon / New York devices
- `tests/test_static_cache_headers.py` (4); `tests/test_myanmar_day_js_parity.py` +15 for `formatDateTime`
- Mutation-checked (no-op resync, no stale-marking, naive-as-local parsing each fail tests); full suite 896 passed

## 2026-12-02 — Order History and Account auto-refresh on every paid/cancelled update

### Summary
`/order-history` and `/account` only loaded once, so a screen left open missed new vouchers, cancellations and the Myanmar day change. Both now refresh themselves silently, like Dashboard Today's overview.

### Changed
- `static/live-refresh.js` (new, shared) — refreshes on WebSocket `order_completed` / `order_cancelled` / `order_updated` + `takeaways_updated` with status paid/completed/cancelled, tab visible/focus, WebSocket reconnect (catches missed events), and Myanmar midnight (30 s watch). 800 ms debounce, single in-flight request.
- `static/order-history.js` — `loadHistory({silent})`: no "Loading…" flash, no toast/error row on failure (last good data stays), stale responses ignored if the user changed date/view meanwhile. Search text, filters and an open detail modal are preserved. At midnight the picker moves to the new day only if it still showed the previous day; a deliberately chosen older date stays.
- `static/account.js` — Overview KPIs + "by cashier (today)" reload; on the History tab the charts/range list reload too. At midnight default end/start/year and date-picker min/max advance (custom ranges untouched).
- `order-history.html`, `account.html` — load `/live-refresh.js`
- Specs: `feature-daily-order-history` (FR-H-LIVE), `feature-account-reports` (FR-A5b) + validation tables
- `tests/test_live_refresh_e2e.py` — 7 real-browser tests (new bill appears without click; search/modal preserved; failed refresh stays quiet; midnight follow / older date untouched; Account KPIs update; Account defaults advance). Disabling the wiring makes all 7 fail.
- No API/schema change

## 2026-12-02 — Extra verification suites for Myanmar ledger day / checkout recording

### Summary
Test-only change (no API/schema/UI change). Adds independent ways to prove paid vouchers are recorded exactly once under the correct Myanmar day.

### Added
- `tests/test_myanmar_day_js_parity.py` — differential test: `static/myanmar-day.js` vs server `voucher_date_for` / `myanmar_calendar_date` across boundaries, month/year ends and leap day (13 tests)
- `tests/test_checkout_reconciliation_stress.py` — concurrent checkouts on file SQLite: every paid order has exactly one voucher, no seq gaps/duplicates, sales report == sum of vouchers
- Mutation-checked: breaking the JS offset, server offset, report ledger filter, voucher sequence or cashier total each makes at least one test fail
- Fixed flaky `test_chaos_double_checkout_and_double_submit_idempotent`: it ran threads on the in-memory `client`, which shares one SQLAlchemy Session across threads (spurious 401 / "transaction is closed"). Now a deterministic sequential replay; real parallel races stay in `test_concurrency_file_sqlite.py` (file SQLite, Session per request). Test-only; production code unaffected.
- Stability: new backend suites 15/15 repeated runs, UI tender/overview/default-date/checkout tests 5/5

## 2026-12-02 — Screens now use the Myanmar ledger day (no more "added to yesterday")

### Summary
The server files every checkout under the Myanmar day (`voucher_date`), but several screens picked "today" from the device clock or UTC (`toISOString()`). Around Myanmar midnight (00:00–06:30 on a UTC/other-timezone device, or always for item-sales trend) they defaulted to — or queried — yesterday, so new vouchers looked like they were going into yesterday's ledger. All "today"/range defaults now come from one Myanmar-day helper.

### Changed
- `static/myanmar-day.js` (new) — `myanmarDay.todayIso / monthIso / monthStartIso / year / addDaysIso` (UTC+06:30, timezone-independent calendar math)
- `static/counter.js` — Sales History, Sales Reports, Item Sales (+ trend range off-by-one fix), Staff/Incentives defaults, chart year
- `static/order-history.js` — default date; `static/account.js` — default range, bounds, today/by-cashier, year (matches server's account window)
- `counter.html`, `order-history.html`, `account.html` — load `myanmar-day.js`
- `tests/test_myanmar_midnight_boundary.py` — checkout with frozen clock at 23:30 / 00:01 / 06:29 / 23:59 Myanmar: voucher, Order History, Daily Vouchers, Sales Reports, daily chart, by-cashier and Today's summary all agree on one day
- `tests/test_pos_ui_e2e.py` — device timezone UTC / Yangon / New York at 00:30 Myanmar → defaults are the Myanmar day (UTC + New York fail without the fix)
- No API/schema change

## 2026-12-02 — Dashboard Today's overview auto-refresh (day rollover + payments)

### Summary
Server totals were already correct (`voucher_date` = Myanmar today), but Counter Dashboard only loaded Overview on page open / tab click. A screen left open overnight kept showing yesterday's data, and new checkouts did not update it. Overview now refreshes silently at Myanmar midnight, when the tab regains focus, and after paid/completed WebSocket events.

### Changed
- `static/counter.js` — `myanmarLedgerDayKey()` (UTC+06:30), 30s day-watch, `visibilitychange`/`focus` refresh, WS `order_completed` / paid `order_updated` → `scheduleDashboardOverviewRefresh()`; `loadDashboardSummary({silent})` avoids blank flash
- `tests/test_pos_ui_e2e.py` — midnight rollover (Playwright clock) + payment-triggered refresh (both fail without the fix)
- No API/schema change; Account page summary unchanged (still loads once)

## 2026-12-02 — Cashier tender fields editable (Cash / KPay / MMQR / Split)

### Summary
Counter checkout auto-filled Grand Total on every `input` event, so Backspace-to-empty immediately snapped the amount back and cashiers could not type the customer's real amount. Tender auto-fill now runs only on programmatic updates (select order, method switch, discount/total change), not while typing.

### Changed
- `static/counter.js` — `checkoutTenderTyping` + `recalculateCheckoutTotalsFromTenderInput()` for `#amount-tendered`, split cash, split KPay/MMQR listeners
- `tests/test_pos_ui_e2e.py` — real keyboard Backspace/type test for cash, KPay, MMQR, split cash (fails without the fix)
- Server validation unchanged: cash ≥ bill; KPay/MMQR exact; split rules as before

## 2026-12-01 — Paid money reports unify on Myanmar `voucher_date`

### Summary
All paid-money report filters/groupings now use the Myanmar checkout ledger day (`Order.voucher_date`), so settlement and charts match “today” / voucher history after Myanmar midnight. Legacy paid rows with null `voucher_date` still fall back to `created_at` inside the same Myanmar day window.

### Changed
- `services/report_access.py` — `paid_ledger_day_clause` / month / year helpers
- `routers/reports.py` — sales period, item-sales (+ trend), daily/monthly charts, category, by-cashier/staff/promoted use ledger clauses; defaults use `myanmar_calendar_date()`
- Hourly trend: day membership = `voucher_date`; hour buckets still `created_at` (no `paid_at` yet)
- Tests: cross-midnight attribution + legacy null-voucher fallback
- Specs: payment-kpay, waiter-incentives, daily-order-history, cashier-reports, voucher-number, FEEDBACK_BACKLOG — paid days = Myanmar `voucher_date`
- Cancellations (all-time) unchanged

## 2026-12-01 — Feedback backlog safe waves (remaining 15)

### Summary
Shipped the remaining owner-feedback items in seven small waves: Myanmar ledger day for “today”/reports, receipt Table label + checkout Time + cut-feed verify, cashier Test Print + Order History Home, sold-out beside name + frozen Serial/Name, slip line numbers/item count + monthly Item Sales, Daily Voucher History + Quick Instruction seed-once, and per-cashier `can_cancel_orders`.

### Changed
- Myanmar day / `voucher_date` for overview + item/period reports; slip times via Myanmar TZ
- Receipt `Table:` + pay-moment `Time:`; cut-feed unit tests
- Counter billing Test Print (cashier ACL); Order History `← Home` + View=Vouchers
- Menu grid: sticky `#`+Name; cashier availability toggle beside name
- Combined kitchen + receipt: `Items: N (lines: M)` + `#n`
- `GET /api/reports/item-sales?period=daily|monthly`
- `GET /api/orders/daily-vouchers`; predefined-instructions seed-once marker
- `User.can_cancel_orders` + Staff Management toggle; cancel endpoints enforce
- Specs: `FEEDBACK_BACKLOG_2026-12-01.md` implement section; full `pytest tests/` gate **832 passed**

## 2026-12-01 — Extra feed before thermal cut (no half-letter slice)

### Summary
Receipt/kitchen ESC/POS payloads now advance paper with `ESC d 6` (and ~96 px white margin in image mode) before the cut command, so the blade no longer clips the last line.

### Changed
- `services/printing/ticket.py` — `CUT_FEED_LINES` / `CUT_MARGIN_PX` + `_append_feed_and_cut`
- `services/printing/receipt.py` — blank lines above cut marker
- Specs + kitchen/receipt print tests

## 2026-12-01 — Chaos & reconciliation audit suite

### Summary
Adversarial 50-order shift reconciliation (zero money drift), OpenAPI fuzz (no 500s), Playwright rage-click/offline/Burmese overflow, and mocked print PNG previews under `test_artifacts/receipt_previews/`. Waiter/Counter now show a reconnecting banner on WS/network loss and guard Submit/Confirm against in-flight double taps.

### Changed
- `tests/test_pos_chaos_audit.py` — chaos / security / financial audit suite
- `static/waiter.js` — `submitOrderInFlight`, `#ws-connection-banner`, offline toasts
- `static/counter.js` — `paymentInFlight`, reconnect banner + network toasts
- `specs/CHAOS_RECONCILIATION_AUDIT_REPORT_2026-12-01.md`
- `.gitignore` — `test_artifacts/`

## 2026-12-01 — Principal QA gate: backend_full + Playwright UI E2E

### Summary
End-to-end reliability audit landed isolated suites for API/RBAC/money/concurrency/mocked print and real-browser multi-viewport journeys. Full `pytest tests/` gate: **807 passed, 0 failed, 0 skipped**. Report: `specs/QA_AUDIT_REPORT_2026-12-01.md`.

### Changed
- `tests/test_pos_backend_full.py` — hardware-free backend/reliability suite (temp DB only)
- `tests/test_pos_ui_e2e.py` — Playwright Chromium E2E against ephemeral uvicorn + temp SQLite
- `tests/test_windows_cashier_printing.py` — missing Windows queue expects checkout `warning` (aligned with receipt wait contract)

## 2026-12-01 — Checkout warns when receipt print fails

### Summary
LAN/Windows receipt send failures no longer only show up later in Print failed. Checkout briefly waits for the receipt job, returns `warning` when it fails, and Counter shows a clear dialog (payment still succeeds). Late/timeout failures still use Print failed + Retry.

### Changed
- `services/printing/print_jobs.py` — `wait_for_job_terminal` / `receipt_warning_for_job`
- `routers/orders.py` — single + table checkout set `warning` on failed receipt job
- `static/counter.js` — receipt-fail dialog after pay + `printJobs.refresh`
- Specs + cashier/print-queue tests

## 2026-12-01 — Print/checkout smoke path restored + documented

### Summary
Local DB was missing an active cashier printer (kitchen-only). Default cashier printer row restored for file-backend E2E; reusable smoke notes + audit script added under `scripts/`.

### Changed
- DB: `Default Cashier Printer` (role=cashier) recreated
- `scripts/SMOKE_PRINT_CHECKOUT.md`, `scripts/smoke_print_checkout_audit.py`

## 2026-12-01 — Stale cashier printer id no longer blocks checkout

### Summary
After a cashier printer was deleted/inactivated, `localStorage.selectedCashierPrinterId` could still be sent on checkout. With **Print Receipt** on, the API rejected payment (`Invalid or inactive cashier printer`) before voucher/print. Empty printer lists now clear storage, and the select no longer falls back to a stale stored id.

### Changed
- `static/counter.js` — `initCashierPrinterSelect` / `getSelectedCashierPrinterId`

## 2026-12-01 — Checkout discount no longer blocks Confirm / voucher print

### Summary
Choosing a checkout discount changed Grand Total but left KPay/MMQR (and matching cash) tender on the old bill, so Confirm Payment stayed disabled and no voucher/receipt could be issued. Tender fields now follow the discounted total (including split mobile clamp when discount drops the bill below KPay+MMQR).

### Changed
- `static/counter.js` — `recalculateCheckoutTotals` syncs amount tendered / split cash when discount changes the bill

## 2026-12-01 — Cashier Image receipts match kitchen speed path

### Summary
Kitchen felt faster after Image densify; cashier receipts stayed slow because they are taller and were still sent as one giant GS v 0 bitmap. Cashier now uses the same pattern: compact one-line item amounts + shared banded raster (256 px) for kitchen and cashier.

### Changed
- `services/printing/receipt.py` — qty/name/pre-tax amount on one line
- `services/printing/ticket.py` — tall images split into GS v 0 bands
- Specs + receipt/kitchen print tests (+ compact receipt image height)

## 2026-12-01 — Waiter phone: Cart/Submit above Menu

### Summary
On phone, Add More / cart focus landed below a 100+ item menu, so staff scrolled the whole menu to reach categories again. Mobile page order is now **Table → Cart/Submit → Menu**; `md+` still menu left / tables+cart right.

### Changed
- `static/waiter.html` — mobile `order-*` (cart `order-2`, menu `order-3`); desktop `md:order-1` / `md:order-2` kept

## 2026-12-01 — Faster 80mm Image-mode slips (Myanmar kept)

### Summary
Image mode stays required for correct Myanmar on thermal printers, but each slip’s raster is shorter: smaller body/banner fonts and tighter padding/line gaps. Same 80mm (`576` px) width; Text mode unchanged.

### Changed
- `services/printing/image_renderer.py` — font 28→22, banner 60→44, reduced gaps/padding

## 2026-12-01 — Print queue delay 0.5s (failed slips still Retry in UI)

### Summary
Inter-slip pause default is now **0.5 s** (was 1 s) so kitchen tickets come out faster while still serializing per printer. Detectable send failures already surface as **Print failed** on Waiter/Counter with per-order **Retry** (`static/print-jobs.js`).

### Changed
- `.env` / `.env.example` — `PRINT_QUEUE_DELAY_SECONDS=0.5`
- `services/printing/print_queue.py` — default delay `0.5`
- Specs + `tests/test_print_queue.py` delay parsing expectations

## 2026-12-01 — Cancel one Order ID no longer voids the whole table bill

### Summary
With Order-ID bills (multiple unpaid orders per table), cancelling the last line of **one** Order ID incorrectly freed the table and the cashier WS/UI cleared the whole merged checkout — sibling items looked cancelled. Server now keeps the table occupied while siblings remain; cashier reloads the remaining bill.

### Changed
- `routers/orders.py` — `_release_table_if_order_fully_cancelled` / `_cancel_order_items_and_release_table` use `_table_has_other_open_orders`
- `static/counter.js` — snapshot checkout source before cancel; reload sibling Order IDs on remote close
- `tests/test_order_id_bills.py` — sibling-cancel + single-order partial-cancel regressions
- `specs/feature-order-cancellation/requirements.md`, `specs/feature-order-id-bills/validation.md`

## 2026-12-01 — Waiter table details show all open Order IDs

### Summary
With Order-ID bills, each dine-in submit is a new unpaid order. Occupied-table details only opened the newest order, so earlier submits looked missing. Waiter now lists every unpaid order (and all lines) for that table.

### Changed
- `static/waiter.js` — `fetchActiveOrdersByTable` + `renderTableDetailsOrders`; cancel/served use each line’s `order_id`
- `static/waiter.html` — cache-bust `waiter.js` so phones pick up the fix

## 2026-11-29 — Waiter mobile: Table → Menu → Cart (no nested scroll trap)

### Summary
Full menu/table data made phone/tablet show only Tables (Cart sat above Menu) and nested `overflow-y-auto` trapped touch scroll. Mobile now uses page scroll in order Table → Menu → Cart/Submit; `md+` keeps dual-pane independent scroll.

### Changed
- `static/waiter.html` — split cart pane; `contents` right wrapper for md+; overflow/overscroll gated to `md:`

## 2026-11-29 — QA audit plan + PrintJob wipe in shared-test helpers

### Summary
Added `specs/qa-full-system-audit-plan.md` and executed P0–P9. Fixed a Shared StaticPool flake: bulk `Order` deletes left orphan `PrintJob` rows; SQLite reused order ids so snapshot receipt tests asserted against leftover kitchen slips (e.g. `CH Tea`).

### Changed
- `tests/test_item_sales_report.py`, `test_menu_stock.py`, `test_menu_sort_order.py`, `test_discount_voucher_filter.py`, `test_menu_backup.py` — delete `PrintJob` before orders
- `tests/test_snapshot_first_names.py` — receipt assertion comment (create_order path has no kitchen slip)

## 2026-11-29 — Money matrix audit (discount / tax / modifiers / payments)

### Summary
Added `tests/test_money_matrix_audit.py` covering plain/%/fixed discounts, tax on/off, takeaway base, modifiers, cash/KPay/MMQR/split, table settle voucher, cancel recompute, daily history + by-cashier report totals.

## 2026-11-28 — Waiter UI: Cart + Submit under tables (right pane)

### Summary
Moved Cart / Submit Order to the right pane. Left (menu) and right (tables → cart → Submit) each scroll independently inside the viewport height so a long menu no longer drives the page scroll or hides Submit/cart lines.

### Changed
- `static/waiter.html` — layout only (menu left; tables + cart/submit right, sticky on desktop)

## 2026-11-28 — Align regression tests with Order-ID bills + stock-at-submit

### Summary
Updated concurrency, e2e, linked-addon, price-safety, print-queue, and voucher startup tests for “new Order ID per dine-in submit” and stock decrement at submit. Startup now adds voucher columns before creating `ix_orders_voucher`.

### Changed
- `main.py` — voucher index repair after column ADD
- Tests listed above (expectations only; product behavior unchanged)

## 2026-11-28 — Fix dine-in submit blocked by legacy UNIQUE index

### Summary
After Order-ID bills, a second unpaid dine-in order on the same table failed on live DBs that still had `idx_one_active_order_per_table*`. Submit now drops those indexes (same transaction), startup repair is centralized, and waiter “Add More” no longer sends `order_id` for dine-in.

### Changed
- `services/schema_repair.py` — drop legacy one-active-order + voucher unique indexes
- `routers/orders.py` — heal before create/submit commit
- `static/waiter.js` — dine-in Add More clears `source_order_id`
- `tests/test_order_id_bills.py` — regression for legacy index heal

## 2026-11-28 — Concurrent waiter load test + SQLite WAL

### Summary
Added `scripts/load_test_waiters.py` (10 waiters × 3 full order lifecycles via httpx/asyncio) with `--isolated` (temp SQLite, ephemeral port, mocked ESC/POS) and `--url` modes. SQLite engine now enables WAL + `busy_timeout` to harden concurrent writes.

### Changed
- `scripts/load_test_waiters.py` — PIN login, menu/tables, dine-in + takeaway append, cash/kpay/mmqr checkout metrics
- `database.py` — SQLite WAL, `busy_timeout=8000`, connect `timeout=30`

## 2026-11-28 — Block item cancel on paid orders + military-grade suite

### Summary
Canceling a line on a `paid` (or already `cancelled`) order is rejected with `400` — matches unpaid-only cancel spec and protects settled money. Added `tests/test_military_grade.py` (mocked printers, isolated DB).

### Changed
- `routers/orders.py` — `PUT .../items/{id}/status` cancel guard
- `tests/test_military_grade.py`

## 2026-11-28 — Stock held in cart UI; DB decrement at submit

### Summary
Waiter cart shows stock left after draft lines (add ↓ / remove ↑). Submit commits the decrement to the DB. Checkout no longer decrements. Cashier cancel after submit does not restock (manual PATCH if kitchen allows). Cashier may still set `stock_qty`.

### Changed
- `apply_submit_stock` on create/submit; `apply_checkout_stock` no-op
- Waiter menu badge = `stock_qty − cart`; i18n / Counter hint updated
- Specs `feature-menu-stock`; `tests/test_menu_stock.py`

## 2026-11-28 — Stock submit gate + Order-ID table vouchers

### Summary
Tracked stock is refused at order submit when qty is short (still decremented only at checkout; qty 0 disables the item). Dine-in no longer batches onto one open order — each waiter submit gets a new Order ID. Cashiers settle a table with one payment / shared voucher; the receipt groups by Order # and prints Cashier.

### Changed
- `services/menu_stock.assert_stock_for_lines` on create/submit; PATCH stock 0 → unavailable
- Dine-in `POST /api/orders/submit` always new Order; `GET .../active-by-table` → list
- `PUT|POST /api/orders/checkout-by-table/{table_id}` + shared voucher (`ix_orders_voucher` non-unique)
- Startup drops legacy unique indexes `idx_one_active_order_per_table*` and `ux_orders_voucher` (no new columns)
- Receipt Order # sections + cashier name fallback; Counter/Waiter UI
- Specs `feature-menu-stock`, `feature-order-id-bills`; tests `test_menu_stock`, `test_order_id_bills`

## 2026-11-28 — Partial cancel history shows voided + kept lines

### Summary
Order History **Partial cancel** (Paid and Cancelled filters) now lists every line on the bill: kept items plus the cashier-cancelled item(s) with Cancelled-by. No DB schema change — uses existing `item_status` / cancel audit columns. Money totals unchanged.

### Changed
- `services/order_history.py` — `history_lines_for_order` for partial voids
- `static/order-history.js` — Cancelled badge / highlight on voided lines
- `tests/test_cancelled_order_history.py`; specs / api-reference

## 2026-11-28 — Menu item serial sort_order (Asc/Desc)

### Summary
Admin can number menu items with a serial `sort_order`. Lists (All and per-category) and the Waiter menu follow that order; Asc/Desc toggle on Admin Menu Items.

### Changed
- `MenuItem.sort_order` + startup ALTER/backfill; create defaults to `max+1`
- `GET /api/menu-items/?sort=asc|desc` (default asc)
- Admin UI: `#` column (inline save), Serial form field, Asc/Desc
- Waiter menu preserves `sort_order`
- Specs `feature-menu-sort-order`; `tests/test_menu_sort_order.py`

## 2026-11-27 — Concurrency-safe checkout/submit + sold-out mains on API

### Summary
SQLite multi-station races: checkout/submit take `BEGIN IMMEDIATE` so double-settle and same-table appends serialize. Ordering a sold-out main item (`is_available=false`) is now refused with `400` (not UI-only). File-SQLite concurrency suite added (mocked printers).

### Changed
- `services/sqlite_lock.py`; `routers/orders.py` submit/create/checkout
- `tests/test_concurrency_file_sqlite.py`

## 2026-11-27 — Reject second checkout on already-paid orders

### Summary
Checkout no longer accepts a second payment on an order that is already `paid` (or `cancelled`). This prevents duplicate payment records / stock side-effects if the cashier retries checkout.

### Changed
- `routers/orders.py` — `400 Order is already paid` / `Cannot checkout a cancelled order`
- `tests/test_checkout_cancellation.py::test_double_checkout_rejected`
- `tests/test_money_invariants.py` — partial-cancel checkout case (all-lines-cancelled auto-voids the order, so that path is no longer a checkout scenario)

## 2026-11-27 — Admin cancelled history includes partial voids

### Summary
Order History **Cancelled** filter now lists fully voided bills **and** paid vouchers that had some lines cancelled (e.g. 1 of 5 voided, 4 paid). UI shows **Partial cancel** badge, `cancelled_amount`, and the voided lines with who cancelled. Paid filter still shows charged lines only.

### Changed
- `services/order_history.py` — cancelled query + `cancel_scope` / `cancelled_amount`
- Order History UI + Excel Cancel Scope column; specs / `docs/user-roles.md`
- `tests/test_cancelled_order_history.py`

## 2026-11-27 — Cashier Cancel Item visible on checkout

### Summary
Cashier could cancel via API but the **Cancel Item** button often did not appear: table/takeaway list payloads omitted line `id`, so the UI skipped the button. Checkout now loads `/details` (with line ids), list items include `id`, and the bill table shows a Cancel Item column.

### Changed
- `schemas.OrderItemDetail.id`; populated on order list / submit paths
- `static/counter.js` — open checkout via `/api/orders/{id}/details`

## 2026-11-27 — Sold-out main item blocks linked submenu add-ons

### Summary
If a main menu item is **In Stock off** (`is_available=false`), waiter/cashier can no longer order it as a **linked** submenu/add-on on another dish. Server returns `400` (no order written). Waiter UI shows those options as Sold Out and disables them. Unlinked add-ons and other POS flows are unchanged; turning In Stock back on restores the linked add-on.

### Changed
- `services/menu_links.resolve_linked_modifier` — refuse sold-out / missing target
- `POST /orders/submit` — validate lines (incl. linked add-ons) **before** creating a new order, so a refused submit leaves no empty orphan order
- `static/waiter.js` — disable sold-out linked options in the customize modal
- Specs: `feature-linked-addons` FR-L4; tests in `tests/test_linked_addons.py`
- `tests/test_cross_feature_regression.py` — sold-out link × cancel RBAC × stock × voucher/Order # × history roles

## 2026-11-26 — Menu Items table: sticky Name / Actions on horizontal scroll

### Summary
Wide Menu Items columns (prices, stock, actions) forced horizontal scroll; the Name column scrolled away so staff could not see which row they were editing. Name stays pinned on the left and Actions on the right while scrolling. Order History Order # column is sticky the same way.

### Changed
- `static/counter.html` / `static/counter.js` — sticky Name + Actions columns
- `static/order-history.html` / `static/order-history.js` — sticky Order #
- `tests/test_cancelled_order_history.py` — assert by order id (shared test DB isolation)

## 2026-11-26 — Kitchen Order # on invoice + history find

### Summary
Paid receipts now print **both** daily `Voucher:` and kitchen-matching `Order: #<id>` so paper slips reconcile. Cashier checkout header shows `Order #`. Order History has a **Find Order # / voucher** box for the loaded day. Checkout **Batch #** remains kitchen submit grouping only (not the order id).

### Changed
- `services/printing/receipt.py` — voucher receipts include `Order: #id`
- Cashier checkout header; Order History search; `docs/user-roles.md`

### Spec / tests
- `specs/feature-voucher-number/`, `specs/feature-daily-order-history/`
- `tests/test_voucher_number.py`, `tests/test_receipt_settings.py`

## 2026-11-26 — Cancelled order history (admin) + cancel actor stamp

### Summary
Admin/root can browse **Cancelled** (or Paid+Cancelled) orders on Order History by day, see Order #, lines, and **who cancelled**. Cancelling a line now stores `cancelled_by_id` + `cancelled_at` (startup ALTER only; existing menu/orders kept). Cashier still sees paid history only.

### Added / changed
- `order_items.cancelled_by_id`, `cancelled_at` (nullable ALTER)
- `GET /api/orders/daily-history?status=paid|cancelled|all` (cancelled/all → admin/root)
- Order History UI status filter (admin); Excel Status + Cancelled By columns

### Spec / tests
- `specs/feature-order-cancellation/`; `tests/test_cancelled_order_history.py`

## 2026-11-26 — Submitted-order cancel: admin and cashier only

### Summary
Waiters can no longer cancel items after Submit (reduces cash-skimming risk). Admin, cashier, and root can cancel. Cashier billing shows **Cancel Item** per line. Waiter cart edits before Submit are unchanged.

### Changed
- `ORDER_CANCEL_ROLES`; item/bulk/legacy cancel paths enforce it
- Waiter UI: Cancel Item removed; Cashier checkout pane: Cancel Item added

### Spec / tests
- `specs/feature-order-cancellation/`; `tests/test_order_cancel_rbac.py`

## 2026-11-25 — Cashier (and admin) can set menu stock_qty

### Summary
Admin and cashier can update remaining `stock_qty` for items that already have stock tracking on. Turning tracking on/off stays admin-only. Setting qty to 0 marks the item sold out; restocking does not auto-enable.

### Added
- `PATCH /api/menu-items/{id}/stock` (`MENU_STOCK_QTY_ROLES`)
- Counter Menu table: qty input + Save on tracked rows (admin + cashier views)

### Spec
- `specs/feature-menu-stock/`; `api-reference.md`

### Tests
- `tests/test_menu_stock_qty_rbac.py`

## 2026-11-25 — Receipt / kitchen slip time uses computer local clock

### Summary
Printed `Time:` on cashier receipts and kitchen slips now converts the stored UTC order timestamp to the **POS machine’s local timezone** (same as the computer clock). Before, the slip showed raw UTC, so Myanmar shops looked several hours early.

### Changed
- `services/slip_time.format_slip_datetime` + checkout/submit print paths in `routers/orders.py`

### Tests
- `tests/test_slip_time.py`

## 2026-11-23 — POS review features (waiter UX, kitchen waiter, menu table, item sales, discount filters, stock)

### Summary
Phased Final Review work: waiter table context bar; kitchen slips show Waiter; Menu Items price table; item-wise sales report; discounted-voucher filters + cashier on history/Excel; opt-in menu stock that decrements **only at checkout**.

### Phase 1 (UI + kitchen)
- Waiter: sticky “Ordering for” bar + Change table → floor pane (`static/waiter.html` / `waiter.js`).
- Kitchen tickets: `Waiter: {username}` on per-item and combined slips.
- Counter Menu Items: table with name, category, price, parcel, discount, tax, price-with-tax, stock, availability, promoted, actions.

### Phase 2 (reports / history)
- `GET /api/reports/item-sales` + `/trend` — qty + revenue for paid/completed, cancelled lines out.
- Daily history `discount=all|order|item|any`; cashier + order/item discount on list, detail, Excel.

### Phase 3 (stock)
- `MenuItem.track_stock` / `stock_qty` (startup ALTER); checkout decrement; short stock → `400`; qty 0 → unavailable + WS; UI hint en/my.
- No restock after paid cancel in v1.

### Specs
- `specs/feature-item-sales-report/`, `specs/feature-discounted-voucher-filter/`, `specs/feature-menu-stock/`; `api-reference.md`.

### Tests
- `tests/test_menu_stock.py`, `tests/test_item_sales_report.py`, `tests/test_discount_voucher_filter.py`, `tests/test_kitchen_waiter_name.py`; Excel column index fix in `test_daily_order_history.py`.

## 2026-11-22 — Menu backup & replace-restore (Admin UI)

### Summary
An admin can download a full live-menu backup from Counter and later restore it by **replacing** the current menu. Built for recovering after a system update that loses or breaks the menu. Sales stay on Excel / Order History for audit and are not re-imported.

### Added
- `GET /api/admin/menu-backup` — versioned JSON download (`restaurantpos.menu_backup` v1): categories (except `__system_archived__`) + non-deleted items (prices, discounts/tax/takeaway, add-ons / linked add-ons, promote / availability). **Read-only**; safe while POS is running.
- `POST /api/admin/menu-restore` — replace live menu from that file. Soft-deletes current items, recreates categories/items, remaps `linked_menu_item_id`. Refused with `400` while any open (non-paid / non-cancelled) order exists. Bad file → `422`. Broadcasts `menu_restored`.
- Counter → Menu Management → **Menu Backup** (Download / Restore from file + confirm). Waiter and Counter reload the catalogue on `menu_restored`.

### Not changed
- Orders, paid history snapshots, staff, printers, receipt settings, tables. Image files are not packaged (URL field only; images unused).

### Spec
- `specs/feature-menu-backup/`; `api-reference.md`.

### Tests
- `tests/test_menu_backup.py` (8: export shape, read-only, round-trip + link remap, open-order block, roles, bad file, paid history untouched, empty restore). Suite: 698 passed.
- Also hardened `tests/test_payment_method_analytics.py` float delta checks with `pytest.approx` (shared-DB totals made exact `==` flake).

## 2026-11-19 — Editable receipt text (shop name, address, phone, thank-you, footer note)

### Summary
An admin can now change the texts printed on the cashier receipt from the Counter screen (Menu Management -> **Receipt Text**). Before, the shop name came from `SHOP_NAME` in `.env` (restart needed) and `Thank you!` was fixed in the code.

### Added
- `GET/PUT /api/admin/receipt-settings` (`admin`, `root`): `shop_name`, `address` (up to 3 lines), `phone`, `thank_you`, `footer_note` (up to 3 lines). Each line at most 32 characters (the printer does not wrap); control characters removed; blank lines dropped; violations `422`. An omitted field keeps its value, `""` clears it.
- New table `receipt_settings` (single row; no change to existing tables). No row / blank field = the original receipt: shop name falls back to `SHOP_NAME` then `My Restaurant`, thank-you to `Thank you!`, everything else prints nothing. The receipt for an installation that never uses the screen is byte-for-byte the same as before (locked in by a golden-string test).
- Receipt layout: shop name, address lines, phone between the top rules; thank-you line and footer lines before the cut line. Money, voucher, item and payment lines are untouched.
- The texts are read when a receipt is printed, so a re-print or a retry of an old order uses the **current** texts (owner decision). If they cannot be read, the receipt prints with the defaults. The "Test Print" slip shows the configured shop name.
- Counter UI block with a per-field character counter (`counter.html`, `counter.js`, `i18n.js` en / my).

### Behaviour to know
- Myanmar letters print correctly only in **Image mode**; Text mode (ESC/POS text) cannot print them. The screen says so.
- Address, phone and footer lines print flush left; the shop name keeps its 2-space indent.

### Spec
- `specs/feature-receipt-text/`; `api-reference.md`, `database-schema.md`, `feature-cashier-receipt-printing`.

### Tests
- `tests/test_receipt_settings.py` (16). Suite: 690 passed. 15 deliberate code breakages: 14 caught, 1 equivalent (a redundant single-line check, the line-count check refuses the same input).
- Browser (throw-away database): form, counters, over-long block, save; a paid order printed in Image mode shows the Myanmar texts correctly. Not tried on a real printer or on 58 mm paper.

## 2026-11-19 — Fix: `GET /api/orders/tables` 500 and the missing "Confirm Delete" label

### Fixed
- `GET /api/orders/tables` answered `500` (`TypeError`, sorting `None` against an int) whenever an open takeaway order existed next to an open table order. Orders that have no table (takeaways) are now left out of this list; they were never a table, and `GET /api/orders/active-takeaways` lists them. Response shape unchanged. (Decision made by the assistant from the endpoint's documented purpose, "checkout-ready tables"; tell me if takeaways should appear here instead.)
- The delete confirmation button showed the raw key `confirm_delete`. Added the `confirm_delete` label to `i18n.js` (en / my).

### Tests
- `tests/test_orders_tables_endpoint.py` (4); `tests/test_snapshot_first_names.py` now also asserts the sold-as name on `/orders/tables`.
- `tests/test_mixed_takeaway_kitchen_slip.py` (6): one dine-in table with some lines takeaway. Locks in that the `(ပါဆယ်)` marker is on the takeaway lines only (both kitchen slip modes, later batches, image mode, receipt, Table Details, Order History) and that the header stays `Table: N`. Suite: 674 passed.

## 2026-11-19 — Linked add-ons (an add-on can follow a main menu item's price)

### Summary
An add-on option (e.g. "extra egg") can now optionally be linked to a main menu item, so when the owner raises that item's price the add-on price follows. Add-ons that are not linked work exactly as before. No database column, table or migration: the two new keys live inside the existing `modifiers_config` JSON.

### Added
- `ModifierOption.linked_menu_item_id` and `price_override` (optional; `0` is a real override). `SelectedModifier.linked_menu_item_id`.
- Saving a menu item: the link target must exist (`404`) and not be the item itself (`422`); a blank add-on name is filled with the target's name; the server stores the effective price in `option.price` (fallback, never `0` by accident); `price_override` without a link and duplicate `(group, name)` in an item with a link are refused (`422`).
- When a main item's price changes, add-ons that follow it (no override) get the new stored price in the same transaction and `menu_item_updated` is sent for the item and each changed holder.
- Deleting a menu item that is still linked is refused with `400`; the message lists the menu items (name + id) that link to it.
- Ordering (create / add to order / submit): a linked add-on is priced by the server from the live menu; the price a screen sends is ignored. The order line snapshot stores `linked_menu_item_id` for future reports (unlinked add-ons store nothing extra).
- Admin form (`counter.js` / `counter.html`): per option a "Link to menu item" select, name auto-fill (only when empty, editable), price shown read-only with "Custom price" / "Follow main price". Waiter screen refreshes linked add-on prices of cart lines when `menu_item_updated` arrives. Labels in `i18n.js` (en / my).

### Not changed
- Recorded money: open bills, paid orders, receipts, kitchen slips, Order History and reports keep the price each add-on was sold at (locked in by tests).
- Add-ons that are not linked still take their price from the waiter's screen (as before).

### Rules (confirmed by the owner)
- Name stays the add-on's own; price = target's `price` only (not discount / takeaway / tax); no option ids (matching by `group` + `name`); defaults D1-D10 in the spec.

### Spec
- `specs/feature-linked-addons/`; `api-reference.md`, `database-schema.md`, `feature-priced-modifiers/requirements.md`.

### Tests
- `tests/test_linked_addons.py` (37). Suite: 664 passed. 22 deliberate code breakages, all caught (a 23rd, in a fallback branch that valid data never reaches, is equivalent).
- Not verified: the admin form and waiter screen in a real browser (helper functions checked with Node only).

## 2026-11-19 — Snapshot-first item names (renaming a menu item no longer rewrites old bills)

### Summary
Prices were already stored per sold line, but several screens showed the **live** menu name instead of the name the line was sold under. After renaming a dish, old bills, the Order History detail and the order lists showed the new name. They now keep the sold-as name, like the receipt, kitchen slip and reports already did.

### Fixed
- `menu_item_name` of an order line is now `menu_item_name_at_sale` first; the live name is used only for legacy lines without one, then `[Deleted Item]` (`GET /orders/`, `/orders/active-by-table/{id}`, `/orders/tables`, `GET /orders/{id}/details`, create / submit / checkout responses, daily Order History). One shared helper (`services/item_names.py`) is used by both code paths.
- Start-up backfill of empty `menu_item_name_at_sale` / `category_name_at_sale` on legacy order lines (from the live name; never overwrites a stored value, never touches `unit_price_at_sale`, never uses the `__system_archived__` category). A legacy line's name is frozen at the first start after upgrading.

### Behaviour to know
- On an **open** bill, lines already ordered keep the old name after a rename and lines added afterwards carry the new name (same as prices).

### Found, not changed
- `GET /api/orders/tables` answers `500` (`TypeError`, sorting `None` against an int) when an open takeaway order and an open table order exist at the same time. No screen calls it today. Separate fix.
- The "promoted sales" report still filters on the live `is_promoted` flag.

### Spec
- `specs/feature-snapshot-first-names/`; `api-reference.md`, `database-schema.md`.

### Tests
- `tests/test_snapshot_first_names.py` (17). Suite: all passing, +17 tests (506 passed on a clean checkout of this commit; measured). 8 deliberate code breakages, all caught.

## 2026-11-19 — Safe menu price changes (no system error when prices change)

### Summary
Checked what happens when the owner raises or lowers a price. The design was already right: every sold line keeps its own price, so open bills, paid orders and reports do not change. But editing the menu could cause a `500` or save a value that broke ordering later. Fixed.

### Already correct (now locked in by tests)
- An open bill keeps the old price on lines already ordered; items added afterwards use the new price (one bill can show both). Paid orders, Order History and the reports never change when a price changes.

### Fixed
- `PUT /api/menu-items/{id}` with `null` for `price`, `name`, `category_id`, `discount_type`, `discount_value`, `tax_type`, `tax_value`, `is_available`, `is_promoted` or `modifiers_config` answered `500`; now `422`.
- `price` / `discount_value` = `NaN` answered `500`; `Infinity` was **saved** and then the answer crashed, after which ordering that item failed. Now `422`.
- Negative price, takeaway price or discount, a percentage discount above 100 %, and a price of 1e308 were saved and later broke ordering (`500`) or the totals. Now `422`.
- Blank menu item name and a `category_id` that does not exist (the item vanished from the menu) were accepted. Now `422` / `404`.
- Ordering: a modifier price of `NaN` / `Infinity` sent by a device answered `500`, and with `Infinity` an order with an infinite total was **created**. Now `422`.
- Ordering an item whose stored data is bad (negative price, infinite price or tax, negative modifier total) answered `500`. Now `400` naming the item, and nothing is saved.
- A percentage item discount above 100 % could push a line below 0 (`500`). It is now capped at the price, like a fixed discount.

### Rules (assistant's choices, easy to change)
- Money fields of a menu item: finite, `0 … 1,000,000,000`. Price `0` stays allowed. Percentages (discount, tax) `≤ 100`. Modifier option prices may be negative but finite and within the same limit.

### Spec
- `specs/feature-menu-price-safety/` (requirements, plan, validation); `api-reference.md`.

### Tests
- `tests/test_menu_price_safety.py` (86). Suite: 610 passed. 18 of 20 deliberate breakages caught; the other 2 are duplicate guards.

### Review checklist
- Security / roles: only `root` / `admin` edit the menu (unchanged).
- Money: recorded lines and totals never recomputed from the live price; a refused order writes nothing.
- Not changed: a waiter's modifier prices still come from the waiter's screen (kept current by `menu_item_updated`); the server does not re-check them against the menu.

## 2026-11-19 — Daily voucher number (restarts at 1 every day)

### Summary
Every paid order now gets a voucher number made of the date and a number that starts at `0001` each day, for example `20261119-0001`. The receipt prints it instead of the old `Order: #<id>`.

### Added
- `orders.voucher_date` (`YYYYMMDD`) and `orders.voucher_seq`, added to existing databases at startup, with a unique index so two orders can never share a number. The API field `voucher_no` is built from the two parts (never stored separately).
- The number is given **at checkout**, in the same transaction as the payment. The day changes at **midnight Myanmar time (UTC+06:30)**. Unpaid and cancelled orders get none, so cancelled orders leave no gaps.
- If two checkouts take the same number at the same moment the checkout is retried with the next number (the payment is never lost); after 5 failed attempts it answers `503` and the order stays unpaid.
- `voucher_no` in the checkout answer, `GET /api/orders/{id}/details`, `PUT /api/orders/{id}/items/{item_id}/status`, order lists, and `GET /api/orders/daily-history`. `null` before payment and on orders from before this change. Clients cannot send it.
- Receipt: first line `Voucher: 20261119-0001` (`Order: #<id>` is still printed for an order that has none). Order History (list, detail window) shows the voucher; the Excel export has a new `Voucher No` column after `Order ID`.
- After `scripts/clear_sales.py` the next voucher of the day is `-0001` again (the next number is read from the orders that exist).

### Not changed
- `orders.id` stays the internal key. Kitchen slips, the Print Jobs page and waiter screens still show `#<id>` (a kitchen slip is printed before payment, when no voucher exists yet).
- Old orders are not renumbered.

### Known limits
- Order History and the sales reports still cut the day at UTC midnight (06:30 Myanmar time). Between 00:00 and 06:30 Myanmar time a voucher carries the new Myanmar date while the order still shows under the previous UTC day. Moving the reports to Myanmar days is a separate change.
- The voucher date is the date of checkout; Order History groups by the date the order was opened.

### Spec
- `specs/feature-voucher-number/` (requirements, plan, validation); `api-reference.md`, `database-schema.md`.

### Tests
- `tests/test_voucher_number.py` (35): Myanmar day boundary (incl. year end, leap day), format, sequence per day, new day restarts, cancelled / failed checkout leave no gap, repeated checkout keeps the voucher, client cannot choose it, roles, clash retried once, 503 after 5 clashes, unique index, receipt text, queued receipt, history, Excel export, clear-sales restart, startup upgrade of an old database. 16 deliberate code breakages were all caught.
- Existing receipt, history-export and kitchen-slip tests updated for the `Voucher:` line / new column. Suite: 524 passed.

### Review checklist
- Security / roles: no new endpoint; checkout roles unchanged (waiter `403`, anonymous `401`); the number is chosen by the server only.
- Money: totals and payment rules untouched; the voucher is saved with the payment in one transaction.
- Edge cases: day boundary, race, repeated checkout, sales cleared, old orders, old queued receipts without a voucher.
- Not verified: a real receipt printer; behaviour of two real devices paying in the same second (simulated in tests).

## 2026-11-18 — Waiter: "Mark as Served" failed after a few taps

### Fixed
- Waiter **Table Details**: after a few **Mark as Served** / **Undo** taps the next tap showed *Load Failed*. The server answered the item update with a body that had **no item `id`**; the panel redrew its list from that answer, so every button pointed at item `undefined` until a second refresh fixed it. On a slow Wi-Fi (or when the refresh arrived first) the broken buttons stayed. Reproduced in the browser: the redraw with `id=undefined` happens on every tap, and is corrected only ~3 ms later on a local machine.

### Changed
- `PUT /api/orders/{order_id}/items/{item_id}/status` now returns `OrderDetailsResponse` (the same body as `GET /api/orders/{order_id}/details`: items with `id` and `menu_item_id`, plus `breakdown_*`). Before it returned `OrderResponseDetail`. All old top-level fields the pages read (`status`, `total_amount`, `items[].item_status`, …) are still there. Shared builder `_build_order_details_response`.

- `scripts/clear_sales.py`: when run without the project's virtual environment it now prints which package is missing and the exact command to use (`venv\Scripts\python.exe scripts\clear_sales.py` / `venv/bin/python scripts/clear_sales.py`) instead of a Python traceback. README *Clear sales only* says to activate the virtual environment first.

### Spec
- `specs/api-reference.md`: response type of the item status endpoint.

### Tests
- `tests/test_item_status_response.py` (15): ids in the answer, answer equals `GET /details`, six serves and six undos in a row, totals unchanged by serving, cancel keeps ids and lowers the total, last-item cancel cancels the order, roles (waiter/cashier/admin/root allowed, no login refused), invalid status `422`, unknown ids `404`. Putting the old response back makes 14 of them fail.

### Review checklist
- Security / roles: unchanged (`POS_ORDER_ROLES`); no new data exposed (same fields as `/details`, which the same roles already read).
- Money: serving / undo never touch `total_amount`; cancel recalculates as before; a paid order's total is still not recalculated.
- Edge cases: last item cancelled → `status = cancelled` and the panel closes; invalid status `422`; unknown order / item `404`.
- Not covered: the `table-dashboard.js` page ignores the answer (it reloads details), so it is unaffected; no automated browser test exists.

## 2026-11-18 — KPay / MMQR payments, Cash / KPay / MMQR per cashier, clear-sales script

### Summary
Checkout now records **Cash**, **KPay** and **MMQR** separately (a split can combine all three), and the admin dashboard shows how much each cashier took by each method. A new script clears sales only and keeps staff, menu, tables and printers.

### Changed (breaking for old clients)
- Checkout no longer accepts `payment_method = mobile_money` or `mobile_money_amount` above 0 (`422`). A counter page left open from before the update must be reloaded; its **Mobile** button is refused, nothing is recorded wrongly.

### Added
- `orders.kpay_amount`, `orders.mmqr_amount`; added to existing databases at startup. `mobile_money_amount` is kept as their sum.
- `PUT /api/orders/{id}/checkout`: `payment_method` `cash | kpay | mmqr | split`; `kpay_amount`, `mmqr_amount`. Response and order details carry both amounts.
- `GET /api/reports/sales/by-cashier`: `cash`, `kpay`, `mmqr`, `mobile_unspecified` per cashier.
- `GET /api/analytics/sales-breakdown`: `kpay`, `mmqr`. `GET /api/reports/sales`: `total_kpay`, `total_mmqr`. `GET /api/orders/daily-history`: payment parts per order.
- Counter: **Cash / KPay / MMQR / Split** buttons; split has KPay, MMQR and Cash inputs. Dashboard → Staff Performance: **Cash / KPay / MMQR by cashier** table. Overview and Sales Reports show KPay and MMQR. Order History shows the method and split parts.
- Receipt: `Payment: KPay`, `MMQR`, or `Split (Cash + KPay + MMQR)` with a line per mobile method.
- `scripts/clear_sales.py` (README: *Clear sales only*). Shows counts by default; `--yes` backs up the SQLite file, then deletes orders, order lines and print jobs and frees every table. `*.db.backup-*` is git-ignored.

### Behaviour
- A cashier in the report is the **login account** that confirmed the payment, not the free-text Cashier Name. Each cashier needs their own PIN.
- KPay + MMQR may not be more than the bill (`400`); cash covers the rest and only extra cash gives change. The server never guesses or adjusts a mobile amount.
- Paying with KPay or MMQR alone: the amount must **equal** the bill (`400` if more or less). A transfer never produces change; only cash can be more than the bill. The counter fills the bill amount in when KPay / MMQR is chosen and keeps **Confirm Payment** disabled until it is exact.
- Every checkout satisfies `cash_amount + kpay_amount + mmqr_amount == total_amount`.
- Mobile money recorded before this change is shown as **Mobile (unspecified)** (only when there is some). It is never counted as KPay or MMQR and never dropped from a total.
- The three reports use the same SQL expressions (`services/payment_totals.py`).

### Fixed
- Checkout refused `NaN` / `Infinity` in `amount_tendered`, `cash_amount`, `kpay_amount`, `mmqr_amount`, `mobile_money_amount` and `discount_value` (`422`). Before, `NaN` marked the order paid with no money counted, `Infinity` marked it paid and then failed to answer (and could break every report summing it), and an infinite discount made the bill 0. Present before this change for the first three fields.
- A `422` caused by `NaN` / `Infinity` is now answered as a normal `422` (`services/validation_errors.py`, same shape as before) instead of a `500`.
- `scripts/clear_sales.py` stops with a message when the database file does not exist (for example run from the wrong folder) instead of creating an empty `pos.db` and reporting 0 orders.
- Counter page: dashboard figures stayed at 0 after the page opened until the Dashboard tab was clicked (variables used before their declaration; present before this change).

### Spec
- `specs/feature-payment-kpay-mmqr/` (requirements, plan, validation); `api-reference.md`, `database-schema.md`; notes in the split-payment and payment-method-analytics specs; final review items 9 and 16.

### Tests
- `tests/test_payment_kpay_mmqr.py` (82), `tests/test_clear_sales.py` (18); four existing test files now pay with KPay/MMQR instead of `mobile_money`. Suite: 474 passed.

### Review checklist
- Security: no new endpoint. Amounts are bounded by the schema (≥ 0, finite) and by the bill. The clear script runs only from the server's command line, deletes nothing without `--yes`, and refuses to delete when it cannot write a backup. The backup contains sales and password hashes and is git-ignored.
- Roles: checkout stays root / admin / cashier (`403` waiter, account). The per-cashier report stays root / admin / account (`403` cashier, waiter). A cashier's own dashboard shows only their own checkouts.
- Money: invariant above tested for every method, split, discount and cents; rejected checkouts leave the order unpaid; report rows add up to the cashier's total.
- Edge cases: KPay/MMQR above, below and exactly the bill (also after a discount), cash still allowed above the bill, split without cash, amounts for a single method, zero amounts, KPay + MMQR equal to the bill, overpaying with cash, old mobile-money rows, existing database without the columns, clearing an already empty database, failure in the middle of clearing.
- Not verified: phone/tablet layout, Burmese labels (new labels are English), a real receipt printer, the script on Windows. The Account page still shows cashier totals without the split.

## 2026-11-16 — Kitchen slip copies with a large COPY banner

### Summary
With **All items on one slip**, admins can print each kitchen slip 1, 2 or 3 times. Every copy starts with a large `COPY 1 / 3` banner (white on a black bar across the paper) so staff can tell the copies apart and see how many there should be.

### Added
- `kitchen_printer_settings.kitchen_slip_copies` (1–3, default 1); added to existing databases at startup.
- `GET/PUT /api/admin/kitchen-printers`: `kitchen_slip_copies` (optional on PUT; omitted keeps the stored value; anything but an integer 1–3 → `422`).
- Menu Management → Kitchen Printer Settings: **Copies** select next to **Kitchen slip**; greyed out while **One slip per item** is selected.

### Behaviour
- Copies apply only to combined kitchen slips. Single-item slips and receipts are always printed once.
- Each copy is its own print job, sent one after another to the same printer. A copy that fails is listed as `… (copy 2/3)` under **Print failed** and Retry prints only that copy.
- With 1 copy nothing changes: no banner, same jobs, same bytes sent to the printer.
- Banner by print mode: image mode draws a black bar with large white text; text mode uses ESC/POS centre + double size + reverse; the file backend writes a framed three-line block.
- The setting is read when the order is submitted, like the slip mode.

### Spec
- `specs/feature-kitchen-slip-mode/` (FR-SM7, plan step 9, validation), `api-reference.md`, `database-schema.md`.

### Tests
- `tests/test_kitchen_slip_mode.py` (52). Suite: 374 passed.

### Review checklist
- Security: no new endpoint; the value is bounded by the schema (1–3, strict integer), so a request cannot make the printer produce an arbitrary number of slips. A bad value already in the database behaves as 1.
- Roles: only root/admin can change it (`403` waiter/cashier/account — tested).
- Money/state: copies add print jobs only; order lines and totals are unchanged (tested).
- Edge cases: 1 copy, `per_item` with copies stored, food + drinks order, one copy failing, printer lost between copies, line cancelled before retry, older client that does not send the field, existing database without the column.
- Not verified: a real thermal printer. In text mode the banner needs ESC/POS reverse printing (`GS B`); a printer without it shows the banner large but black on white.

## 2026-11-16 — Kitchen slip mode: one slip per item or all items on one slip

### Summary
Admins can choose how an order is printed for the kitchen: **One slip per item** (default, as before) or **All items on one slip**. In combined mode each submit prints one slip per printer route, so a mixed order still gives one food slip and one drinks slip.

### Added
- `kitchen_printer_settings.kitchen_slip_mode` (`per_item` | `combined`); added to existing databases at startup.
- `GET/PUT /api/admin/kitchen-printers`: `kitchen_slip_mode` (optional on PUT; omitted keeps the stored value).
- Menu Management → Kitchen Printer Settings: **Kitchen slip** select.

### Behaviour
- The mode is read when the order is submitted. A slip already recorded keeps its form on **Retry**.
- A combined slip sent late or retried leaves out lines cancelled since; if all are cancelled it is not printed and disappears from the **Print failed** list.
- Totals, order lines, batch numbers and `OrderSubmitResponse` are the same in both modes.

### Fixed (tests)
- `tests/conftest.py` now points the app database at a throwaway file before anything imports `database`. `test_order_history_page_routes` boots the real app lifespan, which was running `create_all` / `ALTER TABLE` / startup clean-up on the developer's real `pos.db` on every test run.
- `tests/conftest.py` also sends the file print backend to a throwaway folder, so test slips are no longer appended to the local `*_printer_output.txt` files.

### Spec
- `specs/feature-kitchen-slip-mode/` (requirements, plan, validation); kitchen-printing, print-queue, `api-reference.md`, `database-schema.md`.

### Tests
- `tests/test_kitchen_slip_mode.py` (28). Suite: 350 passed.
- Includes real-socket tests with one listener per printer: in both modes kitchen slips reach only the kitchen printer and the receipt only the cashier printer (LAN and Windows cashier queue).

### Review checklist
- Security: no new endpoint; the setting is validated by the schema (`422` for anything but the two values).
- Roles: only root/admin can read or change it (`401` anonymous, `403` waiter/cashier/account — tested).
- Money/state: printing form never changes totals or lines (tested by submitting the same order in both modes).
- Edge cases: mixed food/drinks, second batch, takeaway, cancelled lines, all lines cancelled, cancelled order, mode changed between failure and retry, unknown stored value, older client that does not send the field, existing database without the column.
- Not verified: a real thermal printer (paper length / cut of a long combined slip), Myanmar-language label for the new control (the form is English-only like the rest of that section).

## 2026-11-16 — Print queue + retry

### Summary
Slips are no longer sent inside the request. Every kitchen slip and receipt is stored as a `print_jobs` row and sent by a background queue: one queue per physical printer, one slip at a time, with a pause between slips (`PRINT_QUEUE_DELAY_SECONDS`, default 1 s). Before, one order with five lines opened five connections to the same printer at once, which is what makes LAN thermal printers drop tickets. A slip that fails is recorded with its reason and can be reprinted.

### Behaviour changes
- `POST /api/orders/submit` and checkout return as soon as the slips are queued. Response shapes are unchanged.
- `warning` on submit still reports a printer that is already offline. A slip that fails later is no longer in `warning`; it becomes `print_status='failed'`, is broadcast as WebSocket `print_job_updated`, and shows in the new **Print failed (N)** button.
- `warning` on checkout is now set only when the receipt could not be queued. This replaces the `Receipt was not printed: <reason>` behaviour from the entry below: the reason is now on the failed print job and in the **Print failed** list.
- Slips still `pending` when the server stops are marked `failed` at the next start (not printed automatically).
- A kitchen slip whose line or order was cancelled while it waited is not printed.

### Added
- Table `print_jobs` (`print_status`: `pending` | `printed` | `failed`, `error_message`, `attempts`). Created automatically at startup.
- `POST /api/orders/{order_id}/retry-print`, `GET /api/orders/{order_id}/print-jobs`, `GET /api/print-jobs/failed`.
- `services/printing/print_queue.py`, `services/printing/print_jobs.py`; queue started/stopped in the FastAPI lifespan.
- Waiter + counter: **Print failed (N)** button, list by order, **Retry** (`static/print-jobs.js`).
- `.env.example`: `PRINT_QUEUE_DELAY_SECONDS`.

### Changed
- Print Test goes through the same per-printer queue.
- LAN "no address" error now points to Menu Management > Printers instead of only `.env` variables.
- `scripts/seed_root.py`: `seed_root(db=...)` creates tables in that session's database (a test was creating them in the real `pos.db`).

### Spec
- `specs/feature-print-queue/` (requirements, plan, validation)
- `specs/feature-cashier-receipt-printing/`, `specs/feature-kitchen-printing/`, `specs/api-reference.md`, `specs/database-schema.md`, `specs/tech-stack.md`

### Tests
- `tests/test_print_queue.py` (36). Suite: 322 passed.

### Review checklist
- Security: new endpoints require a token; retry takes no body; job payloads (receipt amounts) are never returned, only labels. UI writes job text with `textContent`.
- Roles: retry / lists = root, admin, cashier, waiter (`account` → 403). A waiter cannot see or reprint receipts.
- Money/state: no change to totals, payment or order status; printing can never roll them back (tested).
- Data consistency: retry only flips rows that are still `failed`, so a double click cannot print twice.
- Edge cases: printer offline, failure mid-queue, cancelled line/order, unknown order, server restart, queue not running, slips cannot be queued.
- Not verified: real thermal printer and Windows spooler, phone layout, Myanmar UI strings (see `validation.md`).

## 2026-11-16 — Print path review: wrong-printer test slip, hidden receipt errors, false online/offline

### Summary
Review of every print path (kitchen/bar tickets, cashier receipt, Print Test, Check, print log). Kitchen/bar routing and receipt printing behaved correctly end to end over real TCP sockets; the fixes below are for diagnostics that could mislead.

### Fixed
- **Print Test could print on a different printer.** Under Windows print mode, a kitchen/bar/other row with no host reported `target=file` while the slip went to another row's (or the `.env`) LAN host for that route. It now fails with `502` and says the row needs IP:port.
- **Checkout hid why the receipt did not print.** `warning` was always "Receipt printer offline or unreachable"; it is now `Receipt was not printed: <reason>`, the Counter toast shows that reason, and it is written to `logs/printing/print.log`.
- **Windows Check could say "ready" for an unplugged USB printer.** The probe now also reads the queue's work-offline attribute, and reports the port and number of waiting jobs.
- **Admin Check now warned about inactive printers.** Aggregate health lists active printers only.
- **Print log lines could repeat.** When the project folder was reached through a symlink/junction, each print attached another log handler.
- **Tests wrote into the real `logs/printing/print.log`.** Test runs now log to a temp folder.
- **`.env.example` shipped live placeholder printer IPs** (`192.168.1.101-103`). They are now commented out. An existing `.env` copied from the old example still has them and must be edited by hand.

### Spec
- `specs/feature-printer-test-print/` FR-TP3, FR-TP5
- `specs/feature-cashier-receipt-printing/` FR-CR3, FR-CR5
- `specs/api-reference.md`

### Tests
- `tests/test_printer_test_print.py`, `tests/test_printer_named_health.py`, `tests/test_cashier_receipt_printing.py`, `tests/test_windows_cashier_printing.py`, `tests/conftest.py`

### Review checklist
- Security: no new endpoints; error text returned to the client is the exception message already shown by Print Test (no secrets, no stack traces).
- Roles: unchanged (`test-print` / per-printer health admin+root; checkout roles unchanged).
- Money/state: checkout still returns `200` + `paid` when printing fails; no change to totals or order transitions.
- Edge cases: row without host, missing Windows queue name, inactive printers, unreachable LAN host, non-Windows host.
- Not verified: real Windows spooler and physical printers (logic covered with a fake spooler and local TCP listeners only).

## 2026-11-16 — Printer Check (online) + clearer print errors

### Summary
Each Printers row has **Check** (Windows queue / LAN reachability, no paper) plus clearer **Print Test** failure dialogs (`message` + hint to `logs/printing/print.log`). Admin **Check now** also lists every named printer status.

### Spec
- `specs/feature-printer-test-print/` FR-TP5

## 2026-11-16 — Stop re-seeding default printers after admin delete-all

### Summary
Deleting every printer no longer brings back Default Cashier / Kitchen / Bar on the next list. First-install seed still runs once; `KitchenPrinterSettings.default_printers_seeded` records that. (Three defaults appear when `.env` has a drinks LAN host.)

### Spec
- `specs/feature-dynamic-printer-management/`

## 2026-11-16 — Admin Print Test on Printers table

### Summary
Each Printers row has **Print Test** (admin/root). `POST /api/printers/{id}/test-print` sends a short TEST PRINT slip to that printer (Windows queue / LAN host / file) and returns success or a clear `502` error. Does not replace LAN health **Check now**.

### Spec
- `specs/feature-printer-test-print/`

## 2026-11-16 — Restore full Windows printer queue list for cashier setup

### Summary
Admin cashier printer setup again lists **all** Windows queues (USB / Bluetooth / local / network), not a partial network-only set. Enumeration now merges separate LOCAL + CONNECTIONS (+ NETWORK) passes across info levels. Opening Add/Edit Printer refreshes print mode from the API so the Windows queue field is not stuck behind LAN-only fields. Queue picker is a datalist input (select or type exact name).

### Spec
- `specs/feature-windows-cashier-printing/` FR-W3

## 2026-11-15 — seed_root creates tables before inserting root

### Summary
`scripts/seed_root.py` now runs `Base.metadata.create_all` first so a fresh Windows/local install can seed root without a separate “create tables” command (fixes `no such table: users`).

## 2026-11-15 — Kitchen: one slip per line item (modifiers stay under parent)

### Summary
Order submit prints **one kitchen ticket per cart line** again (not one combined slip per printer route). Submenu/modifiers (e.g. မုန့်ဟင်းခါး + ပဲကြော်) still print on that same slip under the parent item (Pattern A). No prices on kitchen tickets. No DB schema change.

### Spec
- `specs/feature-kitchen-printing/` FR-2, FR-6

## 2026-11-15 — Review UI/print polish (#29, #24, #23/#30, #18, #27)

### Summary
Waiter order-details modal shows takeaway / modifiers / notes. Cashier checkout groups lines by batch, shows notes, and uses pre-tax line amounts. Printed receipts include notes and pre-tax line amounts (footer tax unchanged). Selecting an available table no longer jumps the view down to the cart.

### Spec
- `specs/POS_final_review_2026-11-09.md`
- `specs/feature-cashier-receipt-printing/` FR-CR8

## 2026-11-15 — Cashier file-backend receipt without printer host

### Summary
With print backend `file` (no physical printer), selecting a cashier printer that has no `host` no longer aborts receipt dispatch. Receipt text still appends to `cashier_printer_output.txt` for local testing.

### Spec
- `specs/feature-cashier-receipt-printing/` FR-CR7

## 2026-11-15 — Cashier receipt money footer fix

### Summary
Receipt (and checkout pane) now show Subtotal = base + modifiers, Discount = item (+ order) discount, Tax separate, Grand = payable — so Tax is no longer double-implied against a tax-inclusive “Subtotal”.

### Spec
- `specs/feature-cashier-receipt-printing/` FR-CR8

## 2026-11-15 — Cashier receipt text archive

### Summary
Cashier receipts always append to `cashier_printer_output.txt` (same output dir as kitchen), including when printing via Windows queue or LAN — not only when backend is `file`.

### Spec
- `specs/feature-cashier-receipt-printing/` FR-CR7

## 2026-11-15 — Daily Order History + Excel export

### Summary
Admin and Cashier can open `/order-history` (also `/admin/sales-history`, `/cashier/history`), filter paid orders by day, view line details (modifiers + takeaway), and download a structured `.xlsx` via `openpyxl`.

### Also documented (completed work in this release window)
- Menu schema supports priced add-ons via JSON `modifiers_config` (`ModifierGroup` / options; not separate DB tables).
- Line-level `is_takeaway` for dine-in vs takeaway pricing and print tags.
- Waiter POS UI: modifier selection + per-line takeaway toggle.
- Kitchen print: combined batch slips with modifiers and `(ပါဆယ်)` on takeaway lines.
- Daily Order History view + Excel export (this section).

### Spec
- `specs/feature-daily-order-history/`

### API / UI
- `GET /api/orders/daily-history?date=YYYY-MM-DD`
- `GET /api/orders/daily-history/export?date=YYYY-MM-DD`
- `static/order-history.html` + nav **Order History** for root/admin/cashier
- Dependency: `openpyxl`

## 2026-11-15 — Legacy-safe menu `modifiers_config`

### Summary
Older databases without / with NULL `modifiers_config` no longer break Admin menu list or add. Startup still adds the column and now backfills NULLs to `[]`; API schemas coerce null/flat legacy shapes into the current group format.

## 2026-11-14 — Line-level takeaway markers on kitchen + receipt

### Summary
When Waiter ticks 🛍️ Takeaway on a cart line (including dine-in table orders), kitchen slips and cashier receipts mark that line as `{qty}x {name} (ပါဆယ်)` (option B). Cashier checkout UI shows a takeaway badge. Pricing still uses `takeaway_price` via existing dual-pricing rules.

### Spec
- `specs/feature-menu-pricing/` FR-P6
- `specs/feature-kitchen-printing/` FR-6
- `specs/feature-cashier-receipt-printing/` FR-CR6

## 2026-11-14 — Retire menu item photos from UI

### Summary
Admin no longer uploads or edits menu images; Waiter menu cards are text-only. Backend `image_url` stays nullable for API/DB compatibility. Saving a menu item from Admin clears `image_url` so old photos stop appearing. Order totals, kitchen print, and cashier flows are unchanged.

## 2026-11-14 — Kitchen print miss: stop silent file fallback

### Summary
Confirmed that under `windows_printer` with no kitchen/bar LAN host, tickets were written to a local file and treated as success (kitchen got no paper). Now that case returns a submit `warning`, logs an error, and health marks the route offline. Dine-in and takeaway both verified to dispatch kitchen slips. Regression test updated to expect file backup + `RuntimeError` (no silent OK).

## 2026-11-13 — Kitchen printer online check (warn only)

### Summary
`GET /api/printers/health` probes food/drinks LAN reachability. Waiter badge + Admin status panel show online/offline. Order submit still succeeds when offline and returns `warning` (file/dev backend is treated as OK).

## 2026-11-13 — Combined kitchen batch slip (no prices)

### Summary
Order submit prints one kitchen slip per printer route for the whole batch (items + modifiers + notes), instead of one slip per line. Prices stay off kitchen tickets.

## 2026-11-13 — Priced modifiers (sub-menu toppings)

### Summary
Any menu item can have priced modifier groups (Admin UI). Waiters pick toppings with quantity; line totals include `price × qty`. Kitchen tickets use Pattern A (toppings under the parent item). Cashier checkout and receipts show modifiers. Instruction tags remain note-only.

### Spec
- `specs/feature-priced-modifiers/`

## 2026-11-12 — Myanmar vowel shaping for image print

### Summary
Image-mode tickets shape Myanmar text with Pillow RAQM when available, otherwise HarfBuzz + FreeType, so left-side vowels like `ေ` print in visual order. Adds `uharfbuzz` / `freetype-py` and shaping regression tests.

## 2026-11-12 — Printer diagnostic log file

### Summary
Every print job writes diagnostics to `logs/printing/print.log` (backend, render mode, target queue/host, Myanmar font resolution, success/failure). Console logging remains; `logs/` is gitignored.

## 2026-11-11 — Prefer Pyidaungsu for Myanmar print fonts

### Summary
Image-mode kitchen tickets and cashier receipts now prefer `Pyidaungsu.ttf` over NotoSansMyanmar. Bundled MCF Pyidaungsu 2.5.3 Regular under `assets/fonts/` (`Pyidaungsu.ttf` + versioned copy + NOTICE).

## 2026-11-05 — Windows cashier receipt printing

### Summary
Cashier receipts can print to a Windows installed USB/Bluetooth queue (`windows_printer` backend) selected in Admin UI. Under that mode kitchen/bar still use LAN when a host is configured; otherwise file. Spooler errors are mapped to actionable messages. LAN (`escpos_network`) and file backends unchanged.

### Spec
- `specs/feature-windows-cashier-printing/`

### Backend / Frontend / Tests
- `Printer.windows_printer_name`; `GET /api/admin/windows-printers`; `escpos_windows` RAW send
- Counter Admin: Windows print mode + queue dropdown
- `tests/test_windows_cashier_printing.py`; `requirements-windows.txt` (`pywin32`)

## 2026-10-05 — Docker Desktop packaging

### Summary
Linux image and Compose file for Windows Docker Desktop. SQLite and file-backend tickets use named volumes. First boot creates tables and seeds root from `ROOT_USERNAME` / `ROOT_PASSWORD`.

### Files
- `Dockerfile`, `docker-compose.yml`, `.dockerignore`, `entrypoint.sh`

## 2026-07-13 — Cashier name on checkout receipt

### Summary
Checkout stores an optional free-text `cashier_name` and prints `Cashier: …` on the receipt. Counter UI persists the name in `localStorage` (`currentCashierName`).

### Spec
- `specs/feature-cashier-name-on-receipt/`

### Backend / Frontend / Tests
- `Order.cashier_name`; checkout request/response; receipt builder
- Cashier pane name input + checkout payload
- `tests/test_cashier_name_receipt.py`

## 2026-07-13 — Revenue breakdown replaces Include Tax toggle

### Summary
Sales Reports (and Overview) show Net Sales, Tax Collected, and Gross Sales together instead of hiding one view behind a toggle. Cash/Mobile remain visible as payment received.

### Frontend / Spec
- `static/counter.html` / `counter.js` — remove Include Tax toggles; bind `subtotal_revenue`, `total_tax`, `grand_total_revenue`
- Specs + CHANGELOG updated

## 2026-07-13 — Overview Include Tax toggle

### Summary
Today's Overview can switch Gross (with tax) vs Net (without tax) revenue via Include Tax. Cash/Mobile stay as received amounts.

### Backend / Frontend / Spec
- `summary/today` + `sales-breakdown` return subtotal / tax / grand fields
- Overview toggle in `counter.html` / `counter.js`
- Specs + CHANGELOG for sales period reports

## 2026-07-13 — Sales period reports (tax inclusive / exclusive)

### Summary
Admins can load Daily or Monthly paid-order aggregates via `GET /api/reports/sales`, and the Dashboard **Sales Reports** tab toggles Gross (with tax) vs Net (without tax) revenue without re-fetching.

### Spec
- `specs/feature-sales-period-reports/`
- Updated `specs/api-reference.md`, account reports matrix

### Backend
- `SalesPeriodReportResponse`; `GET /api/reports/sales?period=&date=`
- Aggregates orders, subtotal (tax-exclusive), tax, grand total, cash, mobile

### Frontend
- Dashboard sub-tab **Sales Reports** with period picker and Include Tax toggle

### Tests
- `tests/test_sales_period_reports.py`

## 2026-07-13 — E2E release audit tests

### Summary
Added integration coverage for waiter multi-qty submit + table occupied, mixed food/drinks → kitchen/bar hosts, split change due 5000/3000/3000, and admin printer create/404-delete.

### Tests
- `tests/test_e2e_release_audit.py` (4 cases); full suite **204 passed**

## 2026-07-13 — Split payment Change Due display

### Summary
Split checkout shows a highlighted **Change Due** when cash is over-tendered; receipts print Paid via Mobile, Tendered Cash, and Change Due. Mobile input still auto-fills exact cash remaining; cash can be raised for change.

### Frontend / Backend / Tests
- `static/counter.html` / `counter.js` — Change Due box + autofill rules
- `services/printing/receipt.py` — split receipt lines
- `tests/test_split_payment.py` — 5000 / 3000 / 3000 → change 1000

## 2026-07-13 — Split payment checkout

### Summary
Cashiers can split one bill across Cash and Mobile Money. Orders store `cash_amount` and `mobile_money_amount` for accurate reports; single-method checkout remains unchanged.

### Spec
- `specs/feature-split-payment/`
- Updated payment analytics, api-reference, database-schema

### Backend
- `Order.cash_amount` / `mobile_money_amount`; `payment_method` may be `split`
- Checkout validates sum ≥ total; change from excess cash
- Analytics sums applied amounts

### Frontend
- Check Out: Cash / Mobile / Split; split inputs with auto-fill remainder

### Tests
- `tests/test_split_payment.py`

## 2026-07-13 — Dynamic printer management (unified Printer CRUD)

### Summary
Admins create/edit/delete unlimited named printers with roles (`cashier`, `kitchen`, `bar`, `other`). Fresh installs seed only Default Cashier + Default Kitchen. Category tickets map `food`→kitchen and `drinks`→bar (fallback kitchen). Fixed host cards removed from Menu Management.

### Spec
- `specs/feature-dynamic-printer-management/`
- Updated tech-stack, api-reference, database-schema

### Backend
- `models.Printer` replaces `CashierPrinter`
- `GET/POST/PUT/DELETE /api/printers`
- `seed_default_printers` + `scripts/seed_root.py` seed
- Kitchen-printers API = print mode only

### Frontend
- Printer table + Add/Edit modal in `counter.html` Menu Management
- Cashier dropdown still loads `GET /api/printers?role=cashier` on refresh

### Tests
- CRUD + seed + drinks→bar fallback coverage

## 2026-07-13 — Terminal-based cashier printer selection

### Summary
Cashiers pick a dedicated receipt printer per terminal. Selection persists in `localStorage` and is sent as checkout `printer_id`. Backend resolves named `cashier_printers` (fallback: first active / legacy `cashier` route).

### Spec
- `specs/feature-cashier-receipt-printing/` — multi-cashier architecture
- `specs/api-reference.md`, `tech-stack.md`, `database-schema.md`

### Backend
- `CashierPrinter` model + seed from legacy cashier route
- `OrderCheckoutRequest.printer_id`
- `GET /api/printers?role=cashier`, `GET/PUT /api/admin/cashier-printers`
- Checkout print target by `printer_id`

### Frontend
- `#cashier-printer-select` + `localStorage.selectedCashierPrinterId`

### Tests
- `tests/test_cashier_receipt_printing.py` — list API, `printer_id` targeting, invalid id

## 2026-07-13 — Fix ghost table named "None" on startup

### Summary
Startup legacy backfill no longer turns walk-in takeaways (`table_id`/`table_number` null) into a physical table named `"None"`. Existing ghost tables are removed and unlinked.

### Backend / Tests
- `services/legacy_table_backfill.py` — safe backfill + ghost cleanup
- `main.py` lifespan uses the repair helper
- `tests/test_legacy_table_backfill.py`

## 2026-07-13 — Waiter pane color swap (Menu rose / Floor green)

### Summary
Waiter two-pane tints: left Menu+Cart = subtle rose/red; right Tables = subtle emerald/green. Active-order modal + cart qty isolation unchanged.

### Spec / Frontend
- `specs/feature-waiter-two-pane-layout/`
- `static/waiter.html` pane background classes

## 2026-07-13 — Fix Cashier dine-in table name display

### Summary
Check Out header no longer shows a random/numeric id for tables named like `F1`. Labels resolve from the floor-grid table name / `table_id` lookup instead of legacy integer `order.table_number`. Takeaway labels unchanged.

### Spec
- `specs/feature-walk-in-takeaway/requirements.md` — Cashier label rules clarified

### Frontend
- `static/counter.js` — `resolveCashierDineInTableLabel`, `selectOrder` passes `source.name`

## 2026-07-12 — Waiter qty-adjuster isolation audit

### Summary
Verified cart `+`/`-` and modifier-modal qty are isolated from Active Order Modal cancel flow; specs isolation notes tightened; full pytest green (184).

### Spec
- `feature-waiter-cart-breakdown` FR-WB2 isolation
- `feature-waiter-two-pane-layout` cart qty mention
- `feature-predefined-instructions` validation FR-Q3b

### Tests
- `pytest`: 184 passed

## 2026-07-12 — Modifier modal quantity before add-to-cart

### Summary
Customize Item popup includes `+` / `-` quantity (min 1). Add to Cart uses that qty; button total scales with qty × (base + modifiers).

### Spec
- `specs/feature-predefined-instructions/requirements.md` — FR-Q3b

### Frontend
- `static/waiter.html` — `#modifier-modal-qty-*`
- `static/waiter.js` — `modifierModalQty`, `addToCart(..., quantity)`

## 2026-07-12 — Waiter cart inline quantity adjusters

### Summary
New Order Cart lines use `+` / `-` qty controls; qty 0 removes the line. Notes/modifiers retained. Active-order modal unchanged.

### Spec
- `specs/feature-waiter-cart-breakdown/` — FR-WB1c
- `specs/qa_test_plan.md` — Waiter qty check

### Frontend
- `static/waiter.js` — `increaseCartItemQty` / `decreaseCartItemQty` → `updateCartQuantity` → `renderCart()`

## 2026-07-12 — System audit QA test plan

### Summary
Full automated baseline re-verified; added human E2E routine for System Analyst QA.

### Spec
- `specs/qa_test_plan.md`

### Tests
- `pytest`: 184 passed

## 2026-07-12 — Cashier network receipt printing

### Summary
Checkout receipts print from the server over LAN (Pillow/ESC/POS image path shared with kitchen). Cashier UI **Print Receipt** (`issue_receipt`) gates printing; printer failures return `warning` without failing payment. Browser `window.print()` removed.

### Spec
- `specs/feature-cashier-receipt-printing/`
- Updated `specs/tech-stack.md`, `specs/api-reference.md`, `specs/database-schema.md`

### Backend / Frontend / Tests
- `cashier` `PrinterRouteEndpoint`; `SHOP_NAME`; `OrderCheckoutResponse.warning`
- Counter Print Receipt checkbox + toast; admin Cashier printer IP fields
- `tests/test_cashier_receipt_printing.py`

## 2026-07-12 — Pre-E2E system audit (SDD sync)

### Summary
Documentation and frontend health check against current Cashier 3-pane / Waiter two-pane reality. No new product features. Specs updated for modal/pane wording; waiter legacy sidebar DOM fallbacks removed; full pytest green (181).

### Spec
- Synced pane/modal language across walk-in, cancellation, cart-breakdown, payment-method, table-all-view, api-reference, menu-item-tax/discount
- Added `feature-menu-item-tax/implementation.md` and `feature-payment-method-analytics/implementation.md` (explicitly notes **No Receipt / tax exemption is not implemented**)

### Frontend
- `static/waiter.js` — removed orphaned `#waiter-table-details-sidebar` / backdrop fallbacks; modal-only open/close

### Tests
- `pytest`: 181 passed

## 2026-07-12 — Cashier 3-pane billing layout

### Summary
Cashier / Billing is a single-page **Tables | Takeaways | Check Out** grid. Selecting an occupied table or takeaway fills the right pane without a modal; checkout controls and listeners stay intact.

### Spec
- `specs/feature-cashier-three-pane/`
- Updated `specs/feature-counter-ui/requirements.md`

### Frontend
- `static/counter.html` — `#pane-tables`, `#pane-takeaways`, `#pane-checkout`
- `static/counter.js` — selection highlighting; `selectOrder(order, source)`

## 2026-07-12 — Waiter two-pane layout & active-order modal

### Summary
Waiter screen splits into Menu+Cart (left) and Tables/Takeaways (right). Occupied tables and active takeaways open a centered pop-out modal so viewing an order never overrides the new-order cart.

### Spec
- `specs/feature-waiter-two-pane-layout/`
- Updated `specs/feature-waiter-cart-breakdown/` (FR-WB1b)

### Frontend
- `static/waiter.html` — tinted two panes; `#active-order-modal`
- `static/waiter.js` — modal open/close; available tables set cart context only

## 2026-07-11 — Waiter cart footer: Submit below price breakdown

### Summary
Cart sidebar groups price breakdown and Submit Order at the bottom so waiters review totals before confirming.

### Spec
- Updated `specs/feature-waiter-cart-breakdown/requirements.md` (FR-WB1b), `implementation.md`, `validation.md`

### Frontend
- `static/waiter.html` — `#cart-footer` with breakdown then `#submit-order`; table selection moved above footer

## 2026-07-11 — Table grid status labels (Free + compact typography)

### Summary
Floor grid cards show **Free** instead of raw `available` / `AVAILABLE`, with smaller status text so table names stand out.

### Spec
- Updated `specs/feature-table-all-view/requirements.md` (FR-TA5), `implementation.md`, `validation.md`

### Frontend
- `static/table-display.js` — `displayTableStatus()`, typography helpers
- `waiter.js`, `counter.js`, `table-dashboard.js` — consistent status rendering

## 2026-07-11 — Payment method analytics (Cash vs Mobile Money)

### Summary
Checkout requires and persists `payment_method` (`cash` | `mobile_money`). Dashboard Overview shows today/monthly sales split by payment method for reconciliation.

### Spec
- `specs/feature-payment-method-analytics/`
- Updated `specs/database-schema.md`, `specs/api-reference.md`, `specs/feature-counter-ui/requirements.md`

### Backend
- `OrderCheckoutRequest` validates/normalizes payment method
- `GET /api/analytics/sales-breakdown` — today + current month totals by payment method (`routers/analytics.py`)

### Frontend
- `counter.html` / `counter.js` — Cash/Mobile Money toggle buttons at checkout; payment breakdown cards on Dashboard Overview

### Tests
- `tests/test_payment_method_analytics.py` (4 scenarios)

## 2026-07-11 — Cashier takeaway display & order waiter attribution

### Summary
Walk-in takeaway orders no longer show "Deleted Table" / "Unknown" in the Cashier UI. Orders track who opened them via `Order.created_by_id`; API exposes `waiter_name` and Cashier checkout shows **Served by: [Name]**.

### Spec
- Updated `specs/database-schema.md`, `specs/feature-walk-in-takeaway/requirements.md`, `specs/api-reference.md`

### Backend
- `Order.created_by_id` FK + startup migration/backfill from earliest order item
- `waiter_name` / `served_by_name` on `OrderResponseDetail`, `OrderDetailsResponse`, `ActiveTakeawayOrderResponse`
- Set `created_by_id` on new orders in `POST /api/orders/submit` and `POST /api/orders/`

### Frontend
- `static/counter.js` — `cashierOrderDisplayLabel()`, `orderServedByLabel()` for takeaway list + checkout modal

### Tests
- Extended `tests/test_walk_in_takeaway.py` (order + active-takeaways `waiter_name`)

## 2026-07-11 — Table ALL view & compact table names

### Summary
Waiter, Cashier, and Table Dashboard floor grids default to an **ALL** zone tab showing every table in a dense responsive grid. UI strips leading `"Table "` from dine-in labels (e.g. `Table G1` → `G1`); takeaway labels unchanged.

### Spec
- `specs/feature-table-all-view/`
- Updated `specs/feature-table-management/requirements.md`, `specs/api-reference.md`

### Frontend
- `static/table-display.js` — shared `displayTableName()`
- `waiter.js`, `counter.js`, `table-dashboard.js` — ALL tab + grid density + formatted labels

### Tests
- `tests/test_table_all_view.py`

## 2026-07-11 — Menu management RBAC (admin vs cashier availability)

### Summary
Admins retain full menu CRUD. Cashiers may toggle sold-out/in-stock via `PATCH /api/menu-items/{id}/availability` only. Counter Menu Management tab shows availability-only UI for cashiers.

### Spec
- `specs/feature-menu-rbac/`
- Updated `specs/feature-rbac/requirements.md`, `specs/feature-menu-items/requirements.md`, `specs/api-reference.md`

### Backend
- `MENU_AVAILABILITY_ROLES` in `rbac.py`
- `MenuItemAvailabilityUpdate` schema; `PATCH /api/menu-items/{item_id}/availability`

### Frontend
- `counter.html` / `counter.js` — cashier stock toggles; admin-only sections hidden

### Tests
- `tests/test_menu_rbac_availability.py`

## 2026-07-06 — Menu category navigation pills (Counter + Waiter)

### Summary
Category ALL + per-category pills for client-side menu filtering. Counter Menu Management list gains tabs; waiter grid behavior documented (already implemented).

### Spec
- `specs/feature-menu-category-navigation/`

### Frontend
- `counter.html` / `counter.js` — `#menu-category-tabs`, `filterMenu()`, `hidden` row filter
- Waiter: existing `#category-tabs` in `waiter.js` (unchanged)

### Tests
- `tests/test_menu_category_navigation.py`; full suite **166 passed**

## 2026-07-06 — Predefined instruction quick tags

### Summary
Waiters can tap predefined instruction chips in the special-instructions modal; admins manage tags from Menu Management.

### Spec
- `specs/feature-predefined-instructions/`

### Backend
- `PredefinedInstruction` model; CRUD at `/api/predefined-instructions`
- Default Myanmar seed tags on empty table

### Frontend
- `waiter.html` / `waiter.js` — chip buttons append to textarea
- `counter.html` / `counter.js` — admin add/delete tags

### Tests
- `tests/test_predefined_instructions.py`; full suite **165 passed**

## 2026-07-06 — Spec/code baseline audit (SDD sync)

### Summary
Synchronized `specs/` with the current working codebase. Added canonical `database-schema.md` and `api-reference.md`. No new product features.

### Spec updates
- `tech-stack.md`, `mission.md`, `roadmap.md` — pricing, roles, router list, test count (160)
- Feature specs: menu discount/tax, waiter breakdown, walk-in takeaway, RBAC validation (90-day cap)
- New: `feature-menu-item-discount/implementation.md`, `validation.md`; `feature-waiter-cart-breakdown/implementation.md`

### Code cleanup
- Removed unused `_base_price_with_discount()` from `routers/orders.py`

## 2026-07-06 — Per-item menu discount + tax-after-discount pricing

### Summary
Menu items support `discount_type` (`none` / `percentage` / `fixed`) and `discount_value`. Standard POS math: tax is applied on the **discounted** price. Waiter cart shows per-item breakdown (Base | Disc | Tax) and footer includes Total Discount.

### Spec
- `specs/feature-menu-item-discount/` — new requirements
- `specs/feature-menu-pricing/`, `specs/feature-menu-item-tax/`, `specs/feature-waiter-cart-breakdown/` — updated formulas

### Backend
- `MenuItem.discount_type`, `MenuItem.discount_value`; `OrderItem.unit_discount_at_sale`
- `_calculate_order_line_pricing()` — discount then tax; legacy `discount_price` migrated at runtime
- `breakdown_discount_total` on order details / active takeaways; per-item `unit_discount_at_sale` in responses

### Frontend
- `waiter.html` / `waiter.js` — item-level breakdown rows, Total Discount footer row, sidebar item pricing

### Tests
- `tests/test_menu_item_discount.py` — 10% discount + 5% tax on discounted price; grand total formula
- Full suite **160 passed**

## 2026-07-06 — Waiter cart price breakdown (Subtotal / Tax / Grand Total)

### Summary
Waiter cart footer and active-order sidebar show a 3-line price breakdown. Backend `GET /api/orders/{id}/details` returns `breakdown_subtotal`, `breakdown_tax_total`, `breakdown_grand_total`.

### Spec
- `specs/feature-waiter-cart-breakdown/`

### Backend
- `_order_price_breakdown()`; fields on `OrderDetailsResponse` and `ActiveTakeawayOrderResponse`
- `unit_price_at_sale` on `OrderItemDetailsResponse`

### Frontend
- `waiter.html` / `waiter.js` — cart summary + order details sidebar breakdown; live update on takeaway toggle

### Tests
- `tests/test_waiter_cart_breakdown.py` — **1 passed**; full suite **157 passed**

## 2026-07-06 — Per-item tax on menu items

### Summary
Menu items support `tax_type` (`none` / `percentage` / `fixed`) and `tax_value`. Tax is calculated on the active base price (dine-in vs takeaway) at order submit and included in line subtotals. Checkout sums per-line tax for receipt display; legacy 5% global tax replaced.

### Spec
- `specs/feature-menu-item-tax/` — requirements + validation
- `specs/tech-stack.md` — updated checkout tax rules
- `specs/feature-menu-pricing/` — cross-reference

### Backend
- `MenuItem.tax_type`, `MenuItem.tax_value`; `OrderItem.unit_tax_at_sale`
- `_calculate_order_line_pricing()` in `routers/orders.py`
- Checkout uses sum of line taxes (no global 5%)

### Frontend
- `counter.html` / `counter.js` — Tax Type + Tax Value on menu form; checkout tax from lines
- `waiter.js` — `computeUnitTax()` in cart/display pricing

### Tests
- `tests/test_menu_item_tax.py` — **3 passed**; full suite **156 passed**

## 2026-07-06 — Auto-clear empty takeaway orders (last item cancel)

### Summary
When the last active item is cancelled, the order auto-transitions to `cancelled`. Cancelled takeaways are excluded from `active-takeaways` and removed from the UI via `order_cancelled` WebSocket. Waiter cart/sidebar dismisses automatically.

### Spec
- `specs/feature-order-cancellation/` — FR-C4 auto-clear behavior
- `specs/feature-walk-in-takeaway/` — active list removal documented

### Backend
- `_release_table_if_order_fully_cancelled` returns auto-cancel flag; broadcasts `order_cancelled` on full clear
- `GET /api/orders/active-takeaways` excludes `cancelled` orders

### Frontend
- `waiter.js` — `handleRemoteOrderClosed`, always refresh takeaway list; dismiss cart/sidebar
- `counter.js` — only clear checkout on cancelled/paid takeaway updates

### Tests
- `test_last_takeaway_item_cancel_auto_clears_from_active_list` — **passed**; full suite **153 passed**

## 2026-07-06 — Takeaway item-level cancel parity (corrects whole-order UI)

### Summary
Walk-in takeaway now mirrors dine-in for **item-level** cancellation: clicking an active takeaway card opens the order details sidebar with per-item Cancel controls. Removed "Cancel Entire Order" buttons from waiter/cashier UI. Customer name prompt uses modal or native `prompt()` fallback.

### Spec
- `specs/feature-walk-in-takeaway/` — FR-W6/W7: view order sidebar + item cancel parity
- `specs/feature-order-cancellation/` — reframed as item-level primary UX

### Frontend
- `waiter.js` — takeaway card → `openOrderDetails()`; `promptForCustomerName()`; removed whole-order cancel UI
- `counter.js` / `counter.html` — removed cashier Cancel Order button

### Tests
- `tests/test_walk_in_takeaway.py::test_cancel_takeaway_order_item_without_table` — **passed**

## 2026-07-06 — Walk-in customer prompt & whole-order cancellation

### Summary
Walk-in Takeaway button now prompts for optional customer name. New `POST /api/orders/{order_id}/cancel` cancels active orders, frees tables, and broadcasts realtime updates. Cancel Order buttons on waiter cart/sidebar and cashier checkout.

### Spec
- `specs/feature-walk-in-takeaway/` — FR-W4 customer name prompt
- `specs/feature-order-cancellation/` — cancel flow requirements + validation

### Backend
- `POST /api/orders/{order_id}/cancel` — cancel items + order, release table, WebSocket (`order_updated`, `takeaways_updated`, `table_status_changed`)
- Verified `customer_name` on `OrderCreate` / submit (unchanged)

### Frontend
- `waiter.js` — walk-in name prompt; Cancel Order in cart (append) + order details sidebar
- `counter.js` — Cancel Order on checkout panel

### Tests
- `tests/test_order_cancellation.py` — **3 passed**; full suite **151 passed**

## 2026-07-06 — Walk-in takeaway append mode

### Summary
Active walk-in takeaway orders are clickable on the waiter dashboard. Clicking opens cart **Append Mode** bound to `order_id`. `POST /api/orders/submit` accepts optional `order_id` to add batches without creating a duplicate order.

### Spec
- `specs/feature-walk-in-takeaway/` — FR-W6 append parity with occupied tables

### Backend
- `schemas.OrderSubmitRequest.order_id` optional
- `routers/orders.py` — takeaway append lookup (`table_id IS NULL`, open/dining)

### Frontend
- `waiter.js` — `activateTakeawayAppendContext()`, submit sends `order_id`, header "Adding to Takeaway: …"

### Tests
- `tests/test_walk_in_takeaway.py` — +2 scenarios; full suite green

## 2026-07-06 — Direct walk-in takeaway (`table_id = NULL`)

### Summary
Walk-in takeaway orders use no physical table. Waiter attribution via `OrderItem.created_by_id` from JWT session. UI adds **[ + Walk-in Takeaway ]** button; Cashier/kitchen display **🛍️ Takeaway #\<id\>**. Cart items default `is_takeaway=true` with dual pricing.

### Spec
- `specs/feature-walk-in-takeaway/` — requirements, plan, implementation, validation
- Audited: no dummy-table / `is_takeaway_zone` logic in codebase

### Backend
- Verified nullable `table_id` + `created_by_id` on submit; kitchen ticket header `Takeaway #<id>`
- `new_order_batch` WebSocket includes `order_type`

### Frontend
- `waiter.html` / `waiter.js` — walk-in button, cart defaults
- `counter.js` — `formatTakeawayOrderLabel`, cashier takeaway list/checkout headers
- `table-dashboard.html` / `table-dashboard.js` — active walk-in takeaway panel (kitchen board)

### Tests
- `tests/test_walk_in_takeaway.py` — **4 passed**; full suite **146 passed**

## 2026-07-06 — Dual pricing (dine-in vs takeaway per line)

### Summary
Menu items can have an optional `takeaway_price`. Order lines accept `is_takeaway`; server resolves unit price (takeaway price when set, else dine-in base). Waiter cart shows a per-line 🛍️ Takeaway checkbox with live subtotal updates.

### Spec
- `specs/feature-menu-pricing/` — requirements, plan, implementation, validation

### Backend
- `models.py` — `MenuItem.takeaway_price`, `OrderItem.is_takeaway`
- `schemas.py`, `routers/orders.py`, `routers/menu.py`, `main.py` migrations

### Frontend
- `static/counter.html`, `static/counter.js` — optional Takeaway Price on menu form
- `static/waiter.js` — per-line takeaway toggle + dynamic pricing

### Tests
- `tests/test_menu_dual_pricing.py` — **4 passed**; full suite **142 passed**

## 2026-07-06 — Counter primary nav highlighting & category edit modal

### Summary
Dashboard, Cashier/Billing, and Menu Management tabs use enhanced primary styling. Category rename uses a modal instead of `window.prompt`; Edit/Delete were already wired to backend CRUD.

### Spec
- `specs/feature-counter-ui/requirements.md` (new) — FR-N1–FR-N3 primary nav UX
- `specs/feature-category-crud/` — FR-3/FR-4 UI modal + full CRUD matrix

### Frontend
- `static/counter.html` — `.tab-btn-primary` styles; `#category-edit-modal`
- `static/counter.js` — `openCategoryEditModal`, `bindCategoryEditModal`

### Backend
- No API changes (`PUT`/`DELETE` `/api/categories/{id}` already in `routers/menu.py`)

### Tests
- `tests/test_category_crud.py` — **5 passed**; full suite **138 passed**

## 2026-07-06 — Strict password vs PIN login separation

### Summary
Password roles (`root`, `admin`) and PIN roles (`account`, `cashier`, `waiter`) are enforced at login endpoints with explicit **403** responses when the wrong auth method is used.

### Backend
- `routers/auth.py` — `/login` rejects PIN roles; `/login-pin` rejects password roles

### Frontend
- `static/login.js`, `static/pin-login.js` — surface 403 detail messages
- `static/auth.js` — Change Password hidden for PIN roles; export `PIN_ROLES`
- `static/counter.js` — staff form PIN field toggled by role

### Tests
- `tests/test_rbac_security_gaps.py`, `tests/test_rbac.py` — strict login rejection cases
- `tests/test_integrity.py` — fix isolated-run summary assertion
- Full suite: **138 passed** (`PYTHONPATH=. python -m pytest -q`)

## 2026-07-06 — Account role PIN-only authentication (SDD alignment)

### Summary
`account` is now a PIN-based role like `cashier`/`waiter`. Only `root` and `admin` use username + password. Change Password is forbidden for `account`.

### Spec
- `specs/feature-rbac/` — auth matrix, change-password contract, validation checklist
- `specs/feature-account-reports/` — login, provisioning, validation updated

### Backend
- `rbac.py` — `PIN_ROLES` includes `account`; `PASSWORD_ROLES` is `root`/`admin` only
- `routers/auth.py` — change-password `403` for account; login-pin accepts account
- `routers/users.py` — account requires `pin_code`; rejects `password` on staff API

### Frontend
- `static/auth.js`, `static/login.js` — Change Password / password login for `root`/`admin` only
- `static/pin-login.js` — account logs in via PIN → `/account`
- `static/counter.js`, `counter.html` — staff form uses PIN for all roles including account

### Tests
- `tests/test_rbac_security_gaps.py` — account in forbidden change-password cases
- `tests/test_rbac.py` — account PIN provisioning + session tests
- Full suite: **123 passed** (`PYTHONPATH=. python -m pytest -q`)

## 2026-07-05 — Multi-cashier real-time checkout sync

### Summary
When one cashier checks out a table or takeaway order, all other open cashier Counter sessions refresh immediately (table grid, takeaway list, and stale receipt cleared).

### Backend
- `routers/orders.py` — broadcast `order_updated` on checkout alongside `order_completed`

### Frontend
- `static/counter.js` — handle `order_completed`, `takeaways_updated`, and paid `order_updated` via shared `handleRemoteOrderClosed`

### Tests
- Full suite: **121 passed** (`PYTHONPATH=. python -m pytest -q`)

## 2026-07-05 — Cashier denied Staff Performance (SDD alignment)

### Summary
Cashiers may view **own checkout total today** only. Staff Performance APIs and Counter UI (`by-cashier`, `by-order-staff`, dashboard subtab) are **root/admin only**.

### Backend
- `routers/reports.py` — removed `cashier` from `_STAFF_REPORT_ROLES` and `_ORDER_STAFF_ROLES`
- `services/report_access.py` — `can_view_staff_breakdown` / `can_view_all_waiter_sales` → root/admin only

### Frontend
- `static/counter.js` — hide Staff Performance section and charts for cashier

### Spec / Tests
- `specs/feature-cashier-reports/` + `specs/feature-rbac/` — requirements, implementation, validation synced
- `tests/test_cashier_reports.py` — `test_cashier_cannot_view_*` (**403**)
- Full suite: **121 passed** (`pytest -q`)

## 2026-07-05 — Cashier reports & waiter incentives SDD + tests

### Summary
Formalized SDD for cashier ordering inheritance, scoped daily sales, staff breakdown, and promoted-item incentives. Added dedicated pytest modules; backend already complete on `main`.

### Spec
- `specs/feature-cashier-reports/` — requirements, plan, implementation, validation
- `specs/feature-waiter-incentives/` — requirements, plan, implementation, validation

### Tests
- `tests/test_cashier_reports.py` (5)
- `tests/test_waiter_incentives.py` (7)
- Full suite: **84 passed** (`pytest -q`, 2026-07-05)

### Validation
- `PYTHONPATH=. venv/bin/python -m pytest -q` → **84 passed**

## 2026-07-05 — Staff Performance date-range reporting (root QA gap)

### Summary
Counter Dashboard → Staff Performance now supports **daily and monthly** per-cashier and per-waiter breakdowns via a date-range picker (not single-day only).

### Frontend
- `static/counter.html` — `staff-filter-start-date` / `staff-filter-end-date`; presets **Today** and **This Month**
- `static/counter.js` — `getStaffReportDateRange()`, default month-to-date; charts call `by-cashier` / `by-order-staff` with `start_date` + `end_date`

### Spec / Tests
- `specs/feature-rbac/` — requirements (FR-D1), implementation, validation, plan, roadmap synced
- `test_per_cashier_and_waiter_reports` — monthly `by-cashier` range assertion
- `test_phase4_dashboard_ui_contract` — staff date-range UI contract

### Validation
- `PYTHONPATH=. venv/bin/python -m pytest -q` → **72 passed**

## 2026-07-04 — Menu soft delete, category CRUD, and counter UI (`feat/ui-updates` merged)

### Menu item soft delete
- `DELETE /api/menu-items/{id}` sets `is_deleted=true`; blocks when item is on an active unpaid order (`400`).
- Waiter/counter lists use `GET /api/menu-items/` (`is_deleted=false` only).
- Tests: `tests/test_menu_item_soft_delete.py`, `tests/test_sales_integrity.py`

### Category delete fix
- Category delete counts only active menu items (`is_deleted=false`).
- Category with only soft-deleted items can be deleted.
- Tests: `tests/test_category_crud.py`

### Counter UI
- Main navigation active tab state (`setActiveMainTab` in `counter.js`).
- Docs: `specs/feature-menu-items/`, `specs/feature-category-crud/`, `specs/feature-counter-ui/`

## 2026-07-04 - feat(rbac): complete feature delivery (Phases 1–4b)

### Summary
Full RBAC & authorization feature shipped: five-role hierarchy, session/device policy, hierarchical user management, audit logs, role-scoped dashboards, promoted-item waiter incentives, CLI root bootstrap, and automated hierarchy compliance tests.

### Backend
- `rbac.py`, `services/sessions.py`, `services/audit.py`, `services/report_access.py`
- `routers/setup.py`, `routers/root_users.py`; staff API `_reject_privileged_roles_via_staff_api` (403 on admin/root via staff endpoints)
- `scripts/seed_root.py` — production-safe first-root bootstrap
- Models: `UserSession`, `AdminAuditLog`, `Order.checked_out_by_id`, `MenuItem.is_promoted`
- Role-scoped reports, account 93-day cap, checkout/waiter attribution

### Frontend (static JS — not Next.js)
- `/setup`, `/account`, `/counter` (Admin Accounts, Staff Management, Audit Logs, Dashboard, Waiter Incentives)
- `device.js`, role-aware nav (`auth.js`), promo badges (`waiter.js`)

### Spec / Tests
- `specs/feature-rbac/` — requirements, plan, implementation, validation (synced 2026-07-04)
- `tests/test_rbac.py`, `tests/test_rbac_hierarchy.py`, `tests/test_orders_rbac.py`

### Validation
- `PYTHONPATH=. venv/bin/python -m pytest -q` → **72 passed**

## 2026-07-04 - feat/rbac-hierarchy-compliance

### Summary
Automated strict role-creation hierarchy tests; handler-level 403 enforcement for privileged roles on staff API.

### Backend
- `schemas.py`: `UserCreateRequest.role` uses `StaffRole` for handler-level checks
- `routers/users.py`: `_reject_privileged_roles_via_staff_api`

### Tests
- `tests/test_rbac_hierarchy.py` — 5 scenarios (root→admin, admin blocks, floor staff CRUD, floor staff denied, root via staff API blocked)

### Validation
- `PYTHONPATH=. venv/bin/python -m pytest -q` → **72 passed**

## 2026-07-04 - feat/rbac-root-seed-cli

### Summary
Production-safe CLI to create the first `root` user when none exists.

### Backend
- `scripts/seed_root.py` — idempotent; default username `root`; password min 6 chars

### Tests
- `tests/test_rbac.py::test_seed_root_script_creates_first_root`

## 2026-07-04 - feat/rbac-phase4b-promoted-items

### Summary
Phase 4b: `MenuItem.is_promoted`, promoted-by-waiter reporting, Waiter Incentives dashboard (root/admin), promo badges on waiter menu.

### Backend
- `models.py`: `MenuItem.is_promoted`.
- `schemas.py`: `PromotedStaffSalesResponse`; `is_promoted` on menu schemas.
- `main.py`: lifespan `ALTER TABLE menu_items ADD is_promoted`.
- `routers/menu.py`: `toggle-promoted`; create respects `is_promoted`.
- `routers/reports.py`: `GET /api/reports/sales/promoted-by-waiter`.

### Frontend (static JS)
- `counter.html/js`: promoted checkbox, Promote button, Waiter Incentives tab.
- `waiter.js`: ★ Promo badge on menu cards.

### Tests
- `test_promoted_items_full_flow`, `test_phase4b_promoted_ui_contract`

### Validation
- `PYTHONPATH=. venv/bin/python -m pytest -q` → **72 passed** (final suite count)

## 2026-07-04 - feat/rbac-complete

### Summary
**RBAC & Reporting feature delivered:** five-role hierarchy (Phases 1–4b), session policy, user management, role-scoped dashboards, audit logs, and promoted-item waiter incentives.

## 2026-07-04 - feat/rbac-phase4-dashboards

### Summary
Phase 4 UI (excl. 4b): account monthly/date-range reports, role-scoped counter dashboard staff charts, Take Orders nav for cashier/waiter.

### Backend
- `routers/reports.py`: account `monthly-sales` clips to 93-day window instead of rejecting current year.

### Frontend
- `static/account.html`, `account.js` — History tab, 93-day range, daily/monthly charts, cashier breakdown.
- `static/counter.html`, `counter.js` — Staff Performance subtab, `applyDashboardRoleVisibility`, cashier dashboard access.
- `static/auth.js` — **Take Orders** nav link (`/waiter`) for cashier/waiter only.

### Tests
- `test_phase4_dashboard_ui_contract`
- `test_account_monthly_sales_access`
- `test_cashier_cannot_access_monthly_store_sales`

### Validation
- `PYTHONPATH=. venv/bin/python -m pytest -q` → **60 passed**

## 2026-07-04 - feat/rbac-audit-log-viewer

### Summary
Phase 3 UI: root-only Audit Logs tab on Counter screen, connected to `/api/root/audit-logs` with action/date filters.

### Backend
- `routers/root_users.py`: optional `action`, `start_date`, `end_date` query params on audit log list.

### Frontend
- `static/counter.html`: Audit Logs tab + filter bar + table.
- `static/counter.js`: `loadAuditLogs`, root-only tab visibility, forbidden handling.

### Tests
- `test_audit_logs_forbidden_for_non_root`
- `test_audit_logs_filter_by_action`
- `test_audit_logs_invalid_date_range`
- `test_counter_audit_log_ui_contract`

### Validation
- `PYTHONPATH=. venv/bin/python -m pytest -q` → **57 passed**

## 2026-07-04 - rbac/open-decisions-resolved

### Summary
Resolved three RBAC open decisions per product owner approval: root admin-panel superset, cashier daily-only reports, audit PIN redaction.

### Spec
- `specs/feature-rbac/requirements.md` §12 → **Resolved Decisions** table; §3.1, §3.4, §7 FR-A2 updated.

### Backend
- `services/audit.py`: PIN snapshots use `"[REDACTED]"`; `pin_set` / `pin_changed` in `detail_json`.
- `routers/users.py`: pass `pin_set` on create, `pin_changed` on update.

### Tests
- `tests/test_rbac.py::test_audit_log_never_stores_plaintext_pin`

### Validation
- `PYTHONPATH=. venv/bin/python -m pytest -q` → **53 passed**

## 2026-07-04 - docs/sdd-audit-sync

### Summary
SDD alignment audit: synchronized feature `implementation.md` / `validation.md` files with current codebase state; recorded gaps and technical debt honestly.

### Documentation Updates
- **Created** `specs/feature-rbac/implementation.md` (module map, API inventory, known gaps).
- **Updated** `specs/feature-rbac/validation.md` — corrected test claims; added UI implemented vs pending.
- **Updated** `specs/feature-kitchen-printing/validation.md` — 52 passed; RBAC `root+admin`; manual vs automated annotations.
- **Updated** `specs/feature-kitchen-printing/implementation.md` — RBAC wording, takeaway dispatch, test count.
- **Updated** `specs/feature-table-management/validation.md` — checked automated items; documented finalized status + root RBAC.
- **Updated** `specs/roadmap.md` — Phase 0 RBAC baseline, Step 7/8/10 status, current test count.

### Audit Findings (no code changes)
- RBAC: audit log UI, account monthly UI, cashier→waiter nav link still open.
- Table mgmt: PUT validation tests + `table_grid_updated` WebSocket in counter open.
- Kitchen printing: takeaway ticket header untested; escpos missing-host path untested.
- Root has `ADMIN_PANEL_ROLES` superset (staff API) — spec ambiguity documented in `implementation.md`.

### Validation
- `PYTHONPATH=. venv/bin/python -m pytest -q` → **52 passed** (2026-07-04).

## 2026-07-03 - feat/rbac-hierarchy

### Summary
Expanded role-based access control to five roles (`root`, `admin`, `account`, `cashier`, `waiter`), added server-side session/device policy, one-time root setup, admin audit logs, and role-scoped reporting with per-cashier/per-staff breakdowns. Removed legacy `kitchen` login role.

### Backend
- New modules: `rbac.py`, `services/sessions.py`, `services/audit.py`, `services/report_access.py`.
- New routers: `routers/setup.py` (one-time root), `routers/root_users.py` (admin CRUD + audit logs).
- Models: `UserSession`, `AdminAuditLog`, `Order.checked_out_by_id`.
- JWT now includes `jti`; single-device enforcement for `account`, `cashier`, `waiter`.
- Reports: role-scoped access, account 93-day cap, `/api/reports/sales/by-cashier`, `/api/reports/sales/by-order-staff`.
- Startup: promote legacy `admin` user to `root` when no root exists; removed auto-seed default admin.

### Frontend
- `/setup` one-time root setup page.
- `/account` read-only reports page.
- `device.js` for persistent `device_id` on login.
- Cashier may use `/waiter` screen; root treated as admin panel in counter UI.

### Spec / Docs
- Added `specs/feature-rbac/` (requirements, plan, validation).

### Test Coverage Added
- `tests/test_rbac.py` — hierarchy, sessions, setup, reports, checkout attribution.
- Updated `conftest.py`, `test_orders_rbac.py`, `test_deletion_integrity.py`.
- Validation run: `PYTHONPATH=. venv/bin/python -m pytest -q` → `52 passed`.

## 2026-06-24 - feat/kitchen-print-font-fallback

### Summary
Improved image-rendered kitchen ticket output by adding Latin/digit/punctuation fallback font support for mixed Myanmar and English ticket text.

### Backend / Assets
- Added bundled Latin fallback font support using `assets/fonts/NotoSans-Regular.ttf`.
- Added upstream OFL license at `assets/fonts/OFL-NotoSans.txt`.
- Updated image renderer to choose Myanmar font for Myanmar Unicode ranges and Latin fallback font for English labels, numbers, and punctuation.

### Spec / Docs
- Updated kitchen printing requirements, plan, validation, implementation reference, tech stack, and font README for multi-font fallback behavior.

### Test Coverage Added
- Font fallback routing coverage for mixed Myanmar/English/digit/punctuation ticket text.
- Bundled font loadability coverage for Myanmar and Latin font assets.
- Validation run: `PYTHONPATH=. venv/bin/python -m pytest -q` → `44 passed`.

## 2026-06-23 - docs/kitchen-print-font-bundle

### Summary
Bundled Noto Sans Myanmar for kitchen ticket image rendering so deployments can print Myanmar text without requiring `.env` font path configuration.

### Backend / Assets
- Added `assets/fonts/NotoSansMyanmar-Regular.ttf`.
- Added upstream OFL license at `assets/fonts/OFL-NotoSansMyanmar.txt`.
- Extended image renderer font discovery to prefer bundled fonts in `assets/fonts/` and `static/fonts/`, then system fonts, then Pillow fallback.
- Kept `KITCHEN_PRINT_FONT_PATH` as an optional deployment override.

### Spec / Docs
- Updated kitchen printing requirements, plan, validation, and implementation reference with bundled font behavior and troubleshooting notes.
- Updated `specs/tech-stack.md` and `.env.example` to clarify that bundled font auto-discovery is the default path.

### Test Coverage Added
- Bundled Myanmar font auto-discovery regression coverage in `tests/test_kitchen_printing.py`.
- Validation run: `PYTHONPATH=. pytest -q` → `41 passed`.

## 2026-06-23 - feat/kitchen-image-printing

### Summary
Extended kitchen LAN printing with server-side image render mode for Myanmar text compatibility on Xprinter/ESC/POS printers that cannot render Myanmar Unicode text directly.

### Backend Changes
- Added Pillow dependency for ticket image rendering.
- Added `render_mode` and `paper_width_px` to `kitchen_printer_settings`.
- Extended printer settings API:
  - `render_mode`: `text` | `image`
  - `paper_width_px`: `384` | `576`
- Added image renderer and ESC/POS raster payload builder.
- File backend now supports PNG preview output in image mode.
- Network backend can send raster image ESC/POS payloads in image mode.
- Existing text mode remains the default compatibility path.

### Frontend Changes
- Counter → Menu → Kitchen Printer Settings now includes:
  - render mode selector
  - paper width selector for 58mm/80mm printers

### Spec / Docs
- Updated `specs/feature-kitchen-printing/requirements.md`, `plan.md`, and `validation.md`.
- Updated `specs/roadmap.md`, `specs/tech-stack.md`, and `.env.example`.

### Test Coverage Added
- Image mode file backend writes PNG output.
- ESC/POS raster payload builder returns non-empty raster bytes.
- Settings API validates render mode and paper width.
- Validation run: `PYTHONPATH=. pytest -q` → `39 passed`.

## 2026-06-02 - feat/kitchen-lan-printing

### Summary
Implemented Step 9 kitchen LAN printing with admin category-level printer routing
(`drinks` | `food`, default `food`), configurable ESC/POS network backend for
Xprinter printers, and file backend for development without physical hardware.

### Backend Changes
- Added `Category.printer_route` column and startup migration in `main.py`.
- Extended category schemas/API:
  - `CategoryCreate`, `CategoryUpdate`, `CategoryResponse` include `printer_route`
  - `PUT /api/categories/{category_id}` for admin route updates
- Added `services/printing/` module:
  - route resolver with unknown/null → `food` fallback
  - ticket builder (single-item tickets, Myanmar text, takeaway header)
  - `file` and `escpos_network` backends
- Replaced `mock_send_to_printer` in `routers/orders.py` with `dispatch_kitchen_ticket`.
- Print dispatch remains non-blocking on order submit (`return_exceptions=True`).

### Frontend Changes
- Counter menu admin:
  - category create form includes printer route selector
  - category list shows route badge + inline route update (Save)

### Configuration
- Added `.env.example` printer settings (optional env fallback):
  - `PRINTER_BACKEND`, `PRINTER_DRINKS_HOST/PORT`, `PRINTER_FOOD_HOST/PORT`
  - optional `KITCHEN_PRINT_OUTPUT_DIR`
- **Admin UI (preferred):** Counter → Menu → Kitchen Printer Settings
  - print mode (`file` / `escpos_network`)
  - Drinks + Food counter LAN IP/port saved in database

### Backend (UI settings)
- Added `kitchen_printer_settings` + `printer_route_endpoints` tables.
- Added `GET/PUT /api/admin/kitchen-printers` (admin only).
- Print service loads backend + LAN endpoints from DB, with env fallback if host missing.

### Spec / Docs
- Added `specs/feature-kitchen-printing/` (requirements, plan, validation)
- Updated `specs/roadmap.md` Step 9 and kitchen dispatch baseline notes
- Updated `specs/tech-stack.md` orders router description

### Test Coverage Added
- `tests/test_kitchen_printing.py`:
  - route resolver defaults/unknown fallback
  - category API `printer_route` contract + 422 invalid literal
  - drinks/food file routing on mixed submit
  - unknown DB route fallback to food file
  - submit success when print dispatch raises

## 2026-04-20 - feat/table-management

### Summary
Implemented Phase 1 / Step 7 table-management enhancements on branch `feat/table-management` with finalized-order deletion safety (`paid` and `cancelled` only), historical-order detachment, realtime refresh consistency, and expanded automated coverage.

### Backend Changes
- Updated `routers/tables.py` table/zone delete safety checks to use:
  - finalized statuses: `paid`, `cancelled`
  - block condition: any linked order not in finalized set
- Refined blocked-delete API messages to clearly explain eligibility:
  - table delete now states only paid/cancelled orders permit deletion.
- Kept historical integrity behavior:
  - on successful delete, linked finalized orders are preserved and detached via `table_id = NULL`.
- Marked Step 7 status as completed in `specs/roadmap.md`.

### Frontend Changes
- No frontend code changes were required in this branch.
- Existing admin table-management UX in `static/counter.js` already provided:
  - table edit controls (rename + zone reassignment)
  - explicit table delete action with confirmation
  - user feedback paths for success and error responses

### Realtime / Refresh Changes
- Ensured table-grid refresh broadcast consistency in `routers/tables.py`:
  - `update_table` now triggers table-grid refresh after successful update.
  - `delete_table` now triggers table-grid refresh after successful delete.
  - `delete_zone` now triggers table-grid refresh after successful delete.

### Test Coverage Added/Updated
- Updated `tests/test_tables_management.py` expectations for new non-finalized delete semantics.
- Added test coverage for:
  - blocked delete when status is `completed` (treated as non-finalized/unpaid),
  - successful delete when status is `cancelled`,
  - historical detachment (`table_id = NULL`) retention for finalized rows.
- Validation runs:
  - targeted suite passed (`tests/test_tables_management.py` + `tests/test_integrity.py`)
  - full suite passed (`30 passed`).
