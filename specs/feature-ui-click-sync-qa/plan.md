# Plan: Frontend click / sync QA (Phase 2)

1. `tests/test_02_ui_click_sync.py`: launcher (printer mocks) + subprocess uvicorn on a free port + temp DB + seed (root, admin, waiter, cashier, 2 zones / 5 tables, 2 categories, items with add-ons, required group, limited stock).
2. `Gate` (console / pageerror / asset / broken-text) checked after **every** click; `click()` never forces.
3. Helpers: overlay detector (fixed, visible, >= 50 % of viewport), bottom-edge `elementFromPoint` check, horizontal overflow check.
4. Run, find root cause, fix frontend, re-run; mutation-verify each fix (revert -> test fails).
5. Docs: this folder, `CHANGELOG.md`.

## Fixes made (root causes)
| # | Symptom | Root cause | Fix |
|---|---------|-----------|-----|
| 1 | Raw keys on screen (`walk_in_takeaway`, `tax`, `total_discount`, `test_print`) | `i18n.t(key)` returned the key; local `t(key, fallback)` helpers `|| fallback` never fired; 22 keys had no entry; `updateUILanguage` overwrote good markup text with the key | `getTranslation(key, fallback)`; the 4 helpers pass the fallback; markup text kept as `data-i18n-default`; 22 English entries added |
| 2 | Menu table on a phone: Stock **Save** (and Status) cannot be tapped | Sticky Serial+Name (~200 px) and Actions (~230 px) columns are wider than the screen and cover the middle columns | Sticky columns only from `min-width: 768px` |
| 3 | Waiter stock badge wrong after submit (3 - 2 ordered showed 0 / "Out of stock", item locally disabled) | Server stock broadcast arrives **before** the HTTP response; the local "mirror" then decremented a second time | Removed the mirror; `syncMenuStockFromServer()` reads the server value |
| 4 | Waiter "Table details" modal stays open on a bill that was paid / voided elsewhere | `active-by-table` answers 404 for a free table; `refreshOpenTableDetails` threw and the modal never closed (also a 404 console error, and an error toast after voiding the last line) | `fetchOpenOrdersForTable()` asks the table status first and treats 404 as "no orders"; cashier `reloadCashierTableBill` does the same |
| 5 | Admin types a Stock / Serial value, a live re-render resets it, **Save** sends the old value | `renderMenuItems` rebuilt rows over unsaved input | Unsaved edits (and focus) are captured and restored across re-render |
