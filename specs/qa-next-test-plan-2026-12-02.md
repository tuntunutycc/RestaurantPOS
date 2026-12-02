# QA Next Test Plan (brainstorm) — 2026-12-02

Status: **PLAN ONLY — nothing here is implemented.** Per `.cursorrules`, any item that changes behaviour (S1–S4, M3, M4) needs a decision from the owner and a spec + contract update before code.

## 0. Where we are (baseline)

- ~1,234 automated tests; 4 QA phases green (backend core, UI click sync, printer artifacts, chaos/security/financial).
- Live button audit (waiter / cashier / account / table dashboard) and a copy-DB sweep of admin screens, Myanmar language, 390px phone, export + modals: no failures.
- Covered well: money matrix, RBAC, Order-ID bills, split payment, Myanmar day boundary, idempotent submit, hostile input, 50-order shift reconciliation.

## 1. Gaps found while reading the code (evidence-based)

| # | Gap | Evidence | Risk |
|---|-----|----------|------|
| G1 | **No login throttling / lockout.** PIN is 4 digits (10,000 combos). | no rate-limit or failed-attempt logic in `routers/auth.py`, `services/sessions.py` | High if shop Wi-Fi is shared |
| G2 | **`/ws` is unauthenticated** and events carry `total_amount`, table names, menu data. | `main.py` `websocket_endpoint` (no token check); broadcasts in `routers/orders.py` | Medium–High (anyone on the LAN sees live sales) |
| G3 | **JWT secret has an insecure default** if `JWT_SECRET_KEY` is missing (tokens become forgeable). | `auth.py` line 22 | High on a fresh install / Docker without env |
| G4 | `POST /api/upload` and `POST /api/menu-items/upload` still exist, but the current UI never calls them. Admin save sends `image_url: null`. No screen shows a photo. | `main.py`, `routers/menu.py`, `static/` | Not a product gap. Leave the endpoints; do not test or limit them unless photos come back. |
| G5 | **~20 UI strings have no Myanmar translation** (fall back to English): e.g. `sold_out`, `network_offline`, `printing`, `back_to_cashier`, `open_orders`, `tap_to_view_order`. | `static/i18n.js` en vs my keys | Low (UX), cheap to fix |
| G6 | **Tailwind and Chart.js come from CDN.** Shop with LAN but no internet = unstyled UI / no charts. Never tested. | `tech-stack.md`, HTML `<script src=https://...>` | High for real deployment |
| G7 | **No tests for Docker / entrypoint / fresh install / old-schema upgrade.** | no `docker`/`entrypoint` references in `tests/` | Medium–High (first install is a one-shot) |
| G8 | **No coverage tool, no CI.** Cannot see untested lines; one combined run stalled once (~8 min) and was never explained. | `pip list`: no coverage/pytest-cov; no CI config | Medium |
| G9 | **No performance / soak tests.** Reports and history queries unbounded (no pagination) on a growing DB. | `routers/reports.py`, `services/order_history.py` | Medium after months of data |
| G10 | **`counter.js` (6,155 lines) and `waiter.js` (2,720 lines) have only browser-level tests.** Client-side money math is not unit-tested against the server. | `static/`, `tests/` | Medium |
| G11 | Known open items from earlier audits: stock not restored on cancel (documented rule), `PUT /status` `completed` without payment, receipt thousands separators, `Discount: -0.00`, `datetime.utcnow()` deprecation. | `specs/QA_AUDIT_REPORT_2026-12-01.md`, session notes | Low–Medium |

## 2. Plan (ordered by risk to money + data)

### Tier 1 — Security hardening (needs owner decision first)
- **S1 PIN/password throttling.** Decide policy (e.g. 5 wrong tries → 5 min lock per user+IP). Tests: lock after N, unlock after window, correct PIN during lock still refused, other users unaffected, audit-log entry, no user enumeration.
- **S2 WebSocket auth.** Require JWT (query/subprotocol) or accept only same-origin; tests: anonymous refused, wrong role scoped, expired token closed, reconnect still works (`resync.js`).
- **S3 JWT secret guard.** Refuse to start (or log loud + generate) when `JWT_SECRET_KEY` is default; test with env unset.
- **S4 Upload limits.** Dropped. The current screens do not upload or show menu photos.
- Extend `test_04_chaos_audit.py` security class; add review-checklist entries.

### Tier 2 — Money & state edge cases
- **M1 Property-based money oracle** (`hypothesis`): random carts (discount/tax/modifiers/takeaway/qty/cancel) vs independent `Decimal` model; totals, change, split payments, reports must equal ledger to the cent.
- **M2 Client vs server parity:** run `waiter.js` cart math in headless browser for the same random carts and compare with `GET /orders/{id}/details` breakdown.
- **M3 Kyat rounding policy:** confirm with owner whether totals are whole Ks or 2 decimals; add boundary tests (e.g. x.5 Ks, 33.33% discounts).
- **M4 State-machine matrix:** every (order status × item status × role) transition; decide `completed` without payment and stock-on-cancel; lock with tests.
- **M5 Day-boundary & clock:** server TZ ≠ Myanmar, clock jump back/forward, midnight submit→pay across days, month/year rollover (Dec 31 → Jan 1), voucher sequence reset.

### Tier 3 — Durability, install, upgrade
- **D1 Crash atomicity:** kill the process mid-checkout / mid-submit (real file SQLite); reopen; no half-paid order, no orphan items, voucher sequence intact.
- **D2 Old-schema upgrade:** golden `.db` fixtures from earlier versions → start app → `schema_repair`/backfill runs → all reports unchanged.
- **D3 Backup/restore of `pos.db`:** copy while server runs (WAL), restore, totals identical; menu backup restore with corrupted/old-format JSON.
- **D4 Fresh install smoke (Docker + Windows venv):** build image, run `entrypoint.sh` with/without `ROOT_PASSWORD`, health check, first login, first order. Script it as a pytest/shell gate.
- **D5 Disk-full / read-only DB / locked DB:** friendly error, no data loss, no 500 with traceback.

### Tier 4 — Environment & UI
- **U1 No-internet run:** block CDN hosts in Playwright; UI must stay usable. Decide: vendor Tailwind/Chart.js locally (spec change).
- **U2 i18n parity test:** every `en` key exists in `my`; no raw keys; add missing ~20 translations (G5).
- **U3 Device matrix:** Playwright chromium + webkit (iPad Safari) + 390/768/1024 landscape; touch-target size, no horizontal overflow, modal usability.
- **U4 Long-session UI soak:** 8 h open tab with WS reconnects; memory growth; stale-data check after Wi-Fi flaps (builds on LS-3).
- **U5 Accessibility basics:** keyboard focus order, labels, contrast on status colors.

### Tier 5 — Scale & performance
- **P1 Data growth:** seed 50k orders / 200k items; budget: dashboard < 1 s, history day < 500 ms, item-sales month < 1 s; add pagination/indexes if over budget.
- **P2 Concurrency:** extend `scripts/load_test_waiters.py` to 20 waiters + 3 cashiers + 30 WS clients for 10 minutes; zero 5xx, zero lock errors, totals reconcile.
- **P3 WS fan-out:** 100 clients, slow consumer must not block broadcasts.

### Tier 6 — Process (makes everything else stick)
- **Q1** Add `coverage` + `pytest-cov`; report per-module coverage; target ≥ 90% on `routers/orders.py`, `services/*`.
- **Q2** GitHub Actions: full `pytest`, Playwright subset, `pip-audit`, `bandit`, `ruff`.
- **Q3** Find the root cause of the one stalled test (`test_no_endpoint_lets_a_client_edit_a_line_price`): add per-test timeout (`pytest-timeout`), run the suite 5× to catch flakes.
- **Q4** Fix `datetime.utcnow()` deprecations behind tests that pin current behaviour first.

### Tier 7 — Owner / on-site checklist (cannot be automated)
- Real USB + LAN printers: cut position (D5 in backlog), Myanmar glyph rendering, paper-out/offline recovery.
- Phone/tablet Wi-Fi drop & roam; two-device live sync; router reboot mid-service.
- Power loss on the POS PC during an open order; restart and confirm tables/orders.
- Real shift dry-run with 2 waiters + 1 cashier; compare cash drawer vs report.
- Windows clock/timezone check; device battery/sleep behaviour for tablets.

## 3. Suggested execution order

1. Decisions (Section 4) → spec stubs for S1–S4, M3, M4.
2. Q1 coverage + Q3 flake hunt (cheap, tells us where to look).
3. U2 i18n parity + G5 fixes, U1 no-internet check (fast wins; U1 might reveal a deployment blocker).
4. S1–S4 (spec → schema/response → code → tests).
5. M1/M2/M5 property + parity + clock tests.
6. D1–D5 durability and install gates.
7. P1–P3 scale tests, then Q2 CI.
8. Tier 7 checklist with the owner.

Every item: spec/validation update, automated test, review checklist (security / roles / edge cases), CHANGELOG entry on completion.

## 4. Decisions needed from the owner (before code)

1. PIN lockout policy (attempts, window, who can unlock). **Owner 2026-12-02: not decided yet — S1 stays on hold.**
2. WebSocket access: require login token? (affects all screens' reconnect code) — open.
3. Does the shop always have internet? **Owner 2026-12-02: sometimes it drops (LAN only) → U1 is mandatory; vendoring Tailwind/Chart.js locally is likely.**
4. Kyat rounding: whole Ks vs 2 decimals; cash rounding rule if any — open.
5. `completed` without payment and stock-on-cancel: confirm intended rules — open.
6. Is CI (GitHub Actions) wanted, given a single developer? — open.

## 5. Results of the read-only "cheap" checks (2026-12-02)

### U1 No-internet run — **CONFIRMED PROBLEM (G6)**
Method: copy DB on port 8010, Playwright with every non-`127.0.0.1` request aborted (LAN-only shop). Pages: login, pin-login, waiter, table-dashboard, counter (cashier, root), account, order-history.

| Finding | Detail |
|---------|--------|
| Tailwind (`cdn.tailwindcss.com`) is required on **all 8 pages** | blocked → `tailwind` undefined on every page |
| Every `.hidden` element is shown | counter cashier 59/59, counter root 38/38, waiter 13/13, login 2/2 — modals/panels render open, layout is plain unstyled HTML (Times font) |
| `Chart.js` (jsdelivr) missing on counter + account | dashboard charts cannot draw |
| No JS errors thrown | the failure is silent: the screen looks "broken" with no message |
| PIN login page also shows the "Wrong PIN" error text on load | because `hidden` is not applied |

Evidence: screenshots `/tmp/pos_copy/offline_*.png`, data `/tmp/pos_copy/offline_report.json` (not committed).
Impact: if the shop internet drops while a device loads/reloads a page (or a new tablet opens the site), staff see an unusable UI. Online everything passed (previous sweeps).
Fix options (needs a spec + decision, not implemented): (a) vendor the Tailwind browser script + Chart.js into `static/vendor/` (smallest change, still JIT in the browser); (b) build a static Tailwind CSS file with the CLI (best long term, adds a build step). Add a Playwright regression test that blocks external hosts and asserts styled layout + no visible `.hidden` elements.

### U2 i18n parity — **22 keys have no Myanmar text (G5)**
Counts: `en` 183 keys, `my` 161 keys, 0 keys only in `my`. All 22 missing keys are used by the UI; the loader falls back to English text (no raw keys leak), so the impact is mixed-language screens:
`adding_to_takeaway, back_to_cashier, back_to_dashboard, base, choose_one, disc, network_offline, network_online, open_orders, printer_online, printing, select_cashier_printer_first, sold_out, tap_to_view_order, tax, test_print, test_print_failed, test_print_ok, total_discount, walk_in_takeaway, walk_in_takeaway_enabled, ws_reconnecting`.
Also: `cancel_item_confirm` is used in `counter.js` but defined in neither language (relies on call-site fallback). `deleted_table` / `deleted_user` have identical en/my text (check intent).
Plan: add a parity pytest (every `en` key exists in `my`; every key used in HTML/JS exists in `en`), then fill the 22 Myanmar strings (owner to approve wording).

### Status after implementation (same day)
- **U1 / G6 — DONE.** Tailwind 3.4.17 + Chart.js 4.6.2 vendored in `static/vendor/` (pinned by SHA-256); `tests/test_offline_assets.py` (15 tests) blocks the internet in a real browser. Spec: `specs/feature-offline-assets/`.
- **U2 / G5 — DONE.** 22 Myanmar strings + `cancel_item_confirm` added; `tests/test_i18n_parity.py` (6 tests). Owner should review wording. Spec: `specs/feature-i18n-parity/`.
- **Q1 — DONE.** `pytest-cov`, `pytest-timeout`, `.coveragerc`, `requirements-dev.txt`. First full run: **1255 passed, 90 % coverage** (7038 statements, line + branch), 17 min, no test hit the 240 s limit.
- **Q3 — partly:** the per-test timeout is in place; the one earlier stall did not recur in this full run (so far 1 clean run; repeat a few times before calling it fixed).

### Coverage findings → next test targets (from `coverage.json`)
Weakest files: `services/printing/myanmar_shaper.py` 70 %, `services/printing/backends/escpos_windows.py` 71 %, `services/schema_repair.py` 72 %, `services/printing/settings.py` 75 %, `database.py` 80 %, `routers/setup.py` 83 %, `routers/users.py` 85 %, `routers/orders.py` 88 % (106 uncovered lines), `main.py` 89 %.

Money-critical gaps inside `routers/orders.py` (all error/edge branches, none exercised in-process):
1. `checkout_orders_by_table`: table not found (404), no unpaid orders (404), an order already paid (400), cashier-printer selection errors, negative / invalid `discount_type` (400), zero-total share, **voucher-clash retry exhaustion** (IntegrityError loop → error), rollback on unexpected error.
2. `checkout_order` and `checkout_orders_by_table`: **receipt-queue failure after payment** → API `warning` (the payment must stay paid, voucher kept, warning text returned). Shipped earlier but not covered in-process.
3. `update_order_item_status`, `_release_table_if_order_fully_cancelled`, `_canonical_order_for_table`: a few branches.
4. `_daily_history_line` (8 lines) and `_commit_order_write` (7 lines: lock/retry path).

Startup / upgrade gaps (ties to D2): `main.py` `lifespan` (30 lines) and `_ensure_order_items_cancelled_status_constraint` (18 lines), `schema_repair` (10 lines), printer-settings legacy migrations (`migrate_legacy_cashier_printers`, `seed_default_printers`: 22 lines), `setup_root` (5 lines).

Caveat: coverage measures in-process tests only; the Playwright suites run the server in a subprocess, so UI-driven paths are under-reported.

### Proposed "Phase 5" test file(s)
`tests/test_05_checkout_edges.py` (items 1–4 above, with a money assertion on every branch) and `tests/test_05_upgrade_startup.py` (old-schema fixture DBs → `lifespan` → reports unchanged). Both need only temp SQLite; no behaviour change expected, so no spec change beyond a short `specs/feature-checkout-edge-qa/` folder.

## 7. No-printer test round (2026-12-02, owner: test everything except real printers)

The printer is only on the deployed machine, so real-printer checks stay manual. Everything else was run on the dev machine:

| # | Check | Result |
|---|-------|--------|
| 1 | Internet blocked: waiter takes an order and cashier checks it out through the real screens; order ends `paid` with a voucher and the file backend writes a receipt | **pass** — `tests/test_offline_order_flow.py` |
| 2 | Printer fails after payment: order stays paid, response carries a warning (single checkout and table settle) | **pass** — already covered by `tests/test_cashier_receipt_printing.py`, re-run green |
| 3 | Old database opens on a new server: dropped columns restored, legacy one-order-per-table and unique-voucher indexes removed, paid total and voucher intact, menu defaults restored, today's report still answers | **pass** — `tests/test_schema_upgrade.py` |
| 5 | Admin screens in Myanmar at 390px (7 tabs + 5 dashboard sub-tabs): no horizontal overflow, Myanmar text present, no broken or raw text | **pass** — `tests/test_device_and_sync.py` |
| 6 | Wi-Fi drop mid-order: cart survives, nothing saved while offline, no duplicate | **already covered** — `tests/test_04_chaos_audit.py` (offline submit + offline-during-payment) |
| 7 | Two screens: a table dashboard that is already open shows a table become occupied on its own when an order is submitted elsewhere | **pass** — `tests/test_device_and_sync.py` |
| 8 | Midnight / Myanmar day: a checkout is filed under one Myanmar day everywhere; today's summary uses the voucher date, not UTC | **already covered** — `tests/test_myanmar_midnight_boundary.py`, `tests/test_myanmar_ledger_day.py` |
| 9 | Real USB/LAN printers | **not run** — no printer on this machine; do it on the deployed computer |
| 13 | Fresh install: empty database, `scripts/seed_root.py`, server boots, root logs in, wrong password refused, and the repo `pos.db` is untouched | **pass** — `tests/test_fresh_install.py`. Docker is not installed here, so this runs the entrypoint's install steps directly (the script hardcodes port 8000) |
| 14 | Session stability: waiter screen through 20 offline/online drops, menu still renders, no JS errors | **pass** — shortened stand-in for an 8-hour shift, `tests/test_device_and_sync.py` |
| 15 | Image upload | **Not a feature.** No screen uploads or shows a menu photo. Admin save clears `image_url`. The old endpoints remain in the API only. The extra upload test was removed. |

Still waiting on owner decisions: PIN lockout policy (S1), WebSocket authentication (S2), JWT secret guard (S3), Kyat rounding (M3). Image upload is not one of them.

## 6. Start order chosen by owner (2026-12-02)

"Cheap first": Q1 coverage + Q3 flake hunt → U2 i18n parity (+ G5 translations) → U1 no-internet run. Security (S1–S4) waits for decisions 1–2.
