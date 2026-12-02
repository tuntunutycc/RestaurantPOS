# Requirements: Frontend click / sync QA (Phase 2)

## Goal
Prove, in a real browser, that every control a waiter / cashier / admin needs is **clickable**, stays **alive after re-renders**, **recovers** from failed requests, and that the UI and DB agree **without a reload**, including across two devices over WebSocket.

## Scope (no new API, no schema change)
Test-first QA of the static JS frontend (`waiter`, `counter`, `table-dashboard`, `pin-login`, `login`). Fixes are frontend-only; `schemas.py` / `response_model` untouched.

## Rules
- Real headless Chromium, Desktop 1440x900 and Mobile 390x844 (touch, `is_mobile`).
- Isolated server: fresh temp SQLite, started by a launcher that mocks `win32print` and LAN port 9100 **before** the app is imported. Repo `*.db` files are snapshotted and must not change.
- **Zero-tolerance gate**: fail on any `console.error`, `pageerror`, 4xx/5xx static asset, or broken text (`NaN`, `undefined`, `[object Object]`, and an untranslated snake_case i18n key). Only fault-injection tests whitelist the console noise their own injected 4xx/5xx makes.
- **No `force=True`**: Playwright's "receives pointer events" check is the clickability oracle.

## Coverage
1. Clickability + overlay sweep: PIN pad, tables, categories, modifier / takeaway / table-details / category / printer modals (open+close every way, twice, then click the underlying UI), cart +/-, Submit, cashier bill + Confirm Payment, admin menu edit; mobile: bottom-edge buttons not covered, `scrollWidth <= clientWidth`.
2. Post-render dead-button audit: controls created after category switch, cart change, WS-pushed item / table / price / availability change, promote/disable re-render.
3. Stuck-disabled recovery: 500 / 400 / network abort on Submit, Confirm Payment, cashier Cancel Item, waiter served toggle, admin Promote / Save stock / Save item.
4. No-reload reactivity + DB parity: add / qty / submit / void / pay / stock toggle, then reload and compare.
5. Two clients: waiter (mobile) vs admin (desktop); order, stock, availability, settlement reach the other screen within 3 s.

## Non-goals / not in the codebase
Table **transfer** (no endpoint or UI; Phase 1 notes the same), Delete-item native `window.alert` path.
