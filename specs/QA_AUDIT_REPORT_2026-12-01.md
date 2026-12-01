# QA Audit Report — Restaurant POS (2026-12-01)

Principal QA Automation & Full-Stack Reliability verification.  
Scope: Backend/API, SQLite concurrency, mocked print pipelines, Playwright real-browser UI (Desktop / Tablet / Mobile).

## Gate result

| Metric | Value |
|--------|-------|
| Command | `PYTHONPATH=. ./venv/bin/pytest tests/ -q` |
| Result | **807 passed, 0 failed, 0 skipped** |
| Duration | ~125s |
| Live DB | **Not touched** (`pos.db` isolated; suites use `tmp_path` / tempfile SQLite) |
| Physical printers | **Never contacted** (`PRINTER_BACKEND=file` / monkeypatched USB+LAN dispatch) |

## Pass / Fail by category

| Category | Suite / coverage | Result |
|----------|------------------|--------|
| Backend — Auth & RBAC | `tests/test_pos_backend_full.py` + existing `test_auth` / `test_rbac*` / `test_orders_rbac` | **PASS** |
| Backend — Order lifecycle & snapshots | `test_pos_backend_full` (dine-in/takeaway, add-ons, paid locks, menu edit/delete) + `test_snapshot*` | **PASS** |
| Backend — Financial / payments | `test_pos_backend_full` (cash/KPay/split/discount/adversarial) + `test_money_*` / `test_split_payment` / `test_payment_*` | **PASS** |
| Concurrency / stock races | `test_pos_backend_full` (last-unit race, burst writes) + `test_concurrency_file_sqlite` | **PASS** (no `database is locked`, stock never negative) |
| Mocked printing | `test_pos_backend_full` (builders + Kitchen vs Bar routing + Myanmar text) + `test_print_*` / kitchen / cashier / windows (mocked) | **PASS** |
| WebSocket resilience | `test_pos_backend_full` (dead client mid-broadcast + live WS receive) | **PASS** |
| Desktop UI (1440×900) | `tests/test_pos_ui_e2e.py` — page health, cashier checkout + mocked print | **PASS** |
| Tablet UI (768×1024) | Waiter order flow + admin menu visibility | **PASS** |
| Mobile UI (390×844) | Waiter order + takeaway + overflow check | **PASS** |
| Dual-context WS sync | Waiter + admin contexts; stock→0 without reload | **PASS** |

### New suites added this audit

| File | Tests | Notes |
|------|-------|-------|
| `tests/test_pos_backend_full.py` | 12 | Isolated DB; hardware I/O monkeypatched; print builders still execute |
| `tests/test_pos_ui_e2e.py` | 6 | Ephemeral uvicorn + seeded temp SQLite + Playwright Chromium |

## Real bugs found and fixed (with paths)

| # | Bug | Fix |
|---|-----|-----|
| 1 | Checkout returned `warning=None` when LAN/Windows receipt print failed immediately; cashier only saw failure later via Print Queue | `services/printing/print_jobs.py` — `wait_for_job_terminal` / `receipt_warning_for_job`; `routers/orders.py` — attach `warning` after brief wait |
| 2 | Counter UI did not clearly surface receipt-print failure right after Confirm Payment | `static/counter.js` — `notifyCheckoutReceiptOutcome` + `translateOr` dialog after pay |
| 3 | Checkout discount left tender on pre-discount total → Confirm stayed disabled | `static/counter.js` — `recalculateCheckoutTotals` syncs tender / split clamp |
| 4 | Stale `localStorage.selectedCashierPrinterId` after printer delete blocked checkout when Print Receipt was on | `static/counter.js` — `initCashierPrinterSelect` / `getSelectedCashierPrinterId` |
| 5 | Windows missing-queue soft-fail test still expected `warning is None` after product #1 | `tests/test_windows_cashier_printing.py` — expect checkout `warning` containing queue reason (payment still `paid`) |

Specs updated for the checkout warning contract: `specs/api-reference.md`, `specs/feature-cashier-receipt-printing/requirements.md`, `specs/feature-print-queue/requirements.md`.

### Test-script mismatches (not product defects)

- Waiter takeaway E2E: menu taps always open `#modifier-modal` (even with zero options). Test updated to confirm Add before Submit.
- Occupied-table “Add More” modal: waiter dine-in E2E now uses a fresh free table per viewport.

## Environment / safety controls verified

- `pytest`, `httpx`, `playwright` present in project `venv`; Chromium installed for headless UI.
- Backend suite monkeypatches `send_network_ticket` / `print_image_to_network` / `win32print` so TCP:9100 and Windows spooler are never opened.
- UI suite sets `PRINTER_BACKEND=file` and a temp `KITCHEN_PRINT_OUTPUT_DIR`.
- Cancel-after-submit does **not** restock (product rule); covered explicitly in `test_bf_cancel_after_submit_does_not_restock`.

## Remaining physical-hardware-only checks

Perform only when USB / LAN ESC/POS printers are plugged in:

1. **LAN kitchen (TCP 9100)** — submit food vs drinks; confirm Kitchen vs Bar station routing and slip layout (per-item / combined).
2. **LAN / Windows cashier receipt** — checkout with Print Receipt on; verify paper cut, Myanmar glyph rendering (`image` mode), voucher number, change line.
3. **Offline / cable pull** — unplug mid-checkout; confirm payment still succeeds, UI shows warning / Print failed + Retry recovers when printer returns.
4. **Windows spooler queue name** — Admin cashier printer `windows_printer_name` matches Device Manager; missing name still soft-fails with actionable message (already covered mocked).
5. **USB density / paper width** — 58mm vs 80mm receipts and kitchen tickets; no truncated Burmese lines.
6. **Multi-station load** — concurrent kitchen + bar + counter prints under real spooler latency (mocked suite proves non-blocking dispatch only).

## Review checklist (security / roles / edge)

- [x] PIN login/logout + invalid PIN rejected  
- [x] Waiter blocked from checkout / destructive admin menu endpoints  
- [x] Paid order rejects add / cancel / double-pay  
- [x] Snapshot names/prices survive menu edit/delete  
- [x] Stock race: never negative; auto-disable at 0  
- [x] Print builders produce non-empty payloads; hardware mocked  
- [x] UI: no pageerror / broken `NaN`/`undefined`/`[object Object]` on static routes  
- [x] Mobile: no horizontal overflow on waiter after order  
- [x] Cashier Confirm + mocked receipt path does not freeze UI  

## Sign-off

**Status: PASS** — full automated gate green with new backend + Playwright E2E suites; product print-warning/tender/printer-id defects fixed; physical printers remain the only unplugged residual risk.
