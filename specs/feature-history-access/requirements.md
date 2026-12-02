# Requirements: History access for Cashier + Account, per-cashier filter

## Purpose
Shop request: **Cashier** and **Account** must be able to look back at Order history, Voucher history and Cancelled history, and filter them **per cashier**.

## Decisions (confirmed / defaulted — change here first if the shop disagrees)
| # | Decision | Source |
|---|----------|--------|
| D1 | Cashier sees **everything**: paid orders, vouchers, and cancelled (full + partial) history, all cashiers' rows | User ("cashier က အကုန်ပြန်ကြည့်လို့ရအောင်") |
| D2 | Account gets the same three views, **read-only**, via `/order-history` (+ nav link on `/account`) | Default (request said "Cashier ကော Account ကော") |
| D3 | Account keeps the existing **90-day lookback** (`ACCOUNT_MAX_REPORT_DAYS`): a date older than Myanmar today − 89 days → `400` + `ACCOUNT_ACCESS_DENIED_DETAIL` | Default (existing rule FR-A3) |
| D4 | Cashier filter = `Order.checked_out_by_id` for paid/vouchers; for cancelled = user who cancelled ≥ 1 line (`OrderItem.cancelled_by_id`); for `status=all` = union of both | Default |
| D5 | Any history viewer can pick **any** cashier (a cashier is not limited to their own rows) | Default |
| D6 | Waiter stays denied (`403`) | Unchanged |

## API (contract in `schemas.py`)
- `ORDER_HISTORY_ROLES = root, admin, cashier, account`
- `GET /api/orders/daily-history?date=&status=paid|cancelled|all&discount=&cashier_id=` — `cancelled`/`all` now allowed for every history role.
- `GET /api/orders/daily-vouchers?date=&discount=&cashier_id=`
- `GET /api/orders/daily-history/export?date=&status=&discount=&cashier_id=`
- `GET /api/orders/history-cashiers` → `[HistoryCashierOption{id, username, role}]` — dropdown source: non-deleted `cashier` users **plus** any user (any role, even deleted) who has checked out or cancelled something.
- `cashier_id` unknown / no rows → empty list (`order_count = 0`), never an error and never a leak of other rows.
- Account only: `date` < Myanmar today − 89 days → `400`. Applies to list, vouchers and export.

## Money invariants
- Filtering never changes a row's amounts; `grand_total` is the sum over the filtered rows only (paid = charged totals, cancelled = voided amount).
- Filter is applied in the SQL query, so counts/totals/export stay consistent.

## UI (`/order-history`)
- Role guard: `root, admin, cashier, account`.
- **Status** filter (Paid / Cancelled (full + partial) / Paid + Cancelled) visible to every role in Orders view.
- New **Cashier** dropdown (`#history-cashier-filter`): "All cashiers" + `history-cashiers` list; used by Orders, Vouchers and Export; preserved across live refresh.
- Account: date picker `min` = oldest allowed day; Home button → `/account`.
- Nav "Order History" link for cashier, admin, root **and account**.

## Non-goals
- Editing/refunding from history, changing cancel permissions (`can_cancel_orders` untouched).
- Per-cashier restriction (cashier seeing only their own rows).
