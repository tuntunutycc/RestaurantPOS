# QA Full-System Audit Plan (Restaurant POS)

Derived from `specs/mission.md` (money correctness = highest risk), `specs/tech-stack.md` test gates, feature specs, and the current `tests/` map (~71 modules).

## Goals
1. Prove **deterministic money** (discount → tax → modifiers → qty → pay → reports).
2. Prove **order state** (Order-ID bills, cancel, paid locks, stock at submit).
3. Prove **RBAC / PIN** cannot bypass checkout or admin.
4. Prove **concurrency** under SQLite without `5xx` / double-pay / oversell.
5. Smoke **Waiter/Counter UI** layout + submit path (browser).
6. Gate with **full pytest** (zero failed).

## Non-goals
- Physical ESC/POS / USB printers (always mocked).
- Wiping production `pos.db` during audit.
- Visual pixel-perfect design review.

## Risk tiers & how we test

| Tier | Risk | What | How |
|------|------|------|-----|
| **P0** | Money / totals | Discount %, fixed; tax %/fixed/none; takeaway base; modifiers; qty; cancel recompute; cash/KPay/MMQR/split; table settle; history + by-cashier | `test_money_*`, `test_menu_item_*`, `test_payment_*`, `test_money_matrix_audit`, `test_order_id_bills` |
| **P1** | Auth / RBAC | Password vs PIN; waiter cannot checkout; cashier/admin roles; single-device revoke | `test_auth`, `test_rbac*`, `test_orders_rbac`, `test_order_cancel_rbac` |
| **P2** | Stock + Order-ID | Stock gate/decrement at submit; no restock on cancel; new Order ID per dine-in; active-by-table list; shared voucher | `test_menu_stock*`, `test_order_id_bills`, military stock vectors |
| **P3** | Checkout / voucher | Tender validation; change; double checkout blocked; voucher seq; clear-sales restart | `test_checkout_*`, `test_voucher_number`, `test_split_payment`, `test_clear_sales` |
| **P4** | Reports / snapshots | Daily history; item sales; names at sale; deleted menu safety | `test_daily_order_history`, `test_item_sales*`, `test_snapshot*`, `test_sales_*` |
| **P5** | Print (mocked) | Queue, kitchen slip mode, receipt text, offline→failed→retry | `test_print_*`, `test_kitchen_*`, `test_cashier_receipt*`, military print mocks |
| **P6** | Concurrency | Same-table multi Order IDs; last-unit stock race; double pay; no DB locked storm | `test_concurrency_file_sqlite`, military file-SQLite |
| **P7** | Cross-feature / military | Broad regression + hardware-free reliability | `test_cross_feature_regression`, `test_military_grade`, `test_e2e_release_audit`, `test_integrity*` |
| **P8** | UI smoke | Waiter dual-scroll panes; table→cart→submit; Counter loads | Browser against local `:8000` |
| **P9** | Full gate | Entire `tests/` tree | `pytest tests/ -q` → **0 failed** |

## Pass criteria
- Every listed suite: **0 failed**.
- P0 matrix: expected totals match server formula `base → discount → tax(on discounted) → + mods → × qty`.
- P2: second dine-in on same table = new `order_id`, no UNIQUE index errors.
- P6: no `5xx` / `database is locked` in concurrency file tests.
- P8: Submit creates `open` order; layout has independent left/right scroll containers.
- P9: full suite green.

## Execution order
Run P0→P7 as grouped pytest commands, then P8 browser smoke, then P9 full suite. Stop and fix on first hard money/RBAC failure before continuing.

## Results (2026-11-29)

| Tier | Result | Notes |
|------|--------|-------|
| P0–P3 | pass | Money / RBAC / stock+Order-ID / checkout |
| P4 | pass after fix | Orphan `PrintJob` after `Order` wipe + SQLite id reuse broke snapshot receipt name assert; wipe helpers now delete `PrintJob` first |
| P5–P7 | pass | Print mocked / concurrency / military+cross |
| P8 | pass | Waiter dual-scroll panes present; table→cart→submit created `orders.id=45` `open` 1801.8; Counter loads for cashier |
| P9 | **783 passed, 0 failed** | `pytest tests/ -q` (~81s) |

## Results (2026-12-01 re-audit)

| Tier | Result | Notes |
|------|--------|-------|
| P0–P7 | pass | Covered by full suite |
| P8 | pass | Waiter: panes + Add More → cart → Submit; Counter: billing opens multi Order IDs + Cancel Item; Kitchen slip `per_item`/`combined` present; `printJobs` loaded |
| Live API smoke | **25/25 product checks pass** | PIN login, Order-ID×3, sibling cancel keeps table occupied (DB), waiter cancel 403, table settle + voucher, double-pay blocked, takeaway, partial cancel; one smoke assertion bug on nested `tables/grid` shape (not a product fail) |
| P9 | **785 passed, 0 failed** | `pytest tests/ -q` (~80s); includes cancel-sibling Order-ID regressions |

## Results (2026-12-01 principal QA — mocked print + Playwright)

| Tier | Result | Notes |
|------|--------|-------|
| Backend full | pass | `tests/test_pos_backend_full.py` (12) — RBAC, snapshots, money, stock race, WS, builders |
| UI E2E | pass | `tests/test_pos_ui_e2e.py` (6) — Desktop/Tablet/Mobile, takeaway, cashier print mocked, dual-context WS |
| P9 | **807 passed, 0 failed, 0 skipped** | Full report: `specs/QA_AUDIT_REPORT_2026-12-01.md` |
