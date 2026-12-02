# Requirements: Backend core QA (Phase 1) + hardening found by it

## Purpose
`tests/test_01_backend_core.py` is the Phase-1 regression suite for auth/RBAC, order lifecycle + snapshot integrity, money precision and stock. This spec records the rules it pins and the three contract fixes it required.

## Isolation rules
- One fresh SQLite file under `tmp_path` per test; no repo `*.db` is opened.
- All printer I/O mocked (`win32print`, `socket.create_connection` / port 9100); default backend = file backend in `tmp_path`.

## Rules pinned (already true, now covered)
- PIN login: 4 digits, wrong PIN `401`, malformed `422`, admin/root never via PIN (`403`); a newer login revokes the older session (this system's "logout"); no/garbage token `401`.
- Waiter: `403` on checkout (single + by table), cancel/void (order, line, status), menu/category/zone/table writes, availability/stock, and all **store-level** reports. `promoted-by-waiter` and `by-order-staff` stay waiter-**self-only** by design (`feature-waiter-incentives` FR-P2).
- Dine-in: each submit opens a new Order ID; extra items are appended to **takeaway** orders via `order_id`; several open orders on one table are settled together by `checkout-by-table` (one voucher).
- Snapshot: sold-as name/price/modifiers survive menu rename, price change and soft-delete.
- Money: cash change, KPay/MMQR exact, split with change, item discount + tax, checkout discount, 2-dp rounding, underpay `400`, duplicate payment `400`.
- Stock (opt-in): submit decrements, `0` flips `is_available=false`, over-order `400` and atomic; **cancel after submit does not restock** (`feature-menu-stock`: restore-on-cancel is an explicit non-goal).

## Contract fixes (FR-QA-1..3)
| # | Rule | Before | After |
|---|------|--------|-------|
| FR-QA-1 | `PUT /api/orders/{id}/status` on a `paid` / `completed` / `cancelled` order may not change the status | a paid bill could be re-opened or voided (lines stamped cancelled) | `400` |
| FR-QA-2 | `PUT /api/orders/{id}/status` cannot settle: `paid` is refused (use checkout, which records tender/voucher); `completed` needs a checkout role | a waiter could mark any order `paid` with no money, no voucher | `paid` → `400`; `completed` as waiter → `403` |
| FR-QA-3 | Checkout `discount_type=percentage` with `discount_value > 100` | accepted; bill paid at `0` | `422` (schema validator, same rule as menu `discount_value`) |

## Not in the codebase (so not tested as features)
No logout endpoint, no table transfer/merge-tables endpoint, no service-charge setting, dine-in has no append-to-open-order (each submit = new Order ID). See the Phase-1 report.
