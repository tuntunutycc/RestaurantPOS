# Requirements: Daily Order History + Excel Export

## Purpose
Admin and Cashier need a **day-scoped list of paid orders** with line-item detail (modifiers + takeaway) and a one-click **Excel (.xlsx) export** for reconciliation / bookkeeping.

## Scope
- New static page: `/order-history` (aliases: `/admin/sales-history`, `/cashier/history`)
- API list + Excel download for one calendar day
- Roles: `root`, `admin`, `cashier`, `account` (account read-only, 90 days) — see `specs/feature-history-access/`

## Non-goals
- Aggregated charts (existing Sales Reports)
- Editing / refunding historical orders
- Waiter access (waiter stays denied)

## Data rules
- **Statuses:** `paid`, `completed` only
- **Day filter:** Myanmar checkout ledger day — `Order.voucher_date == YYYYMMDD`; legacy null `voucher_date` falls back to `created_at` inside the Myanmar day window (same convention as `GET /api/reports/sales`)
- **Default UI date:** Myanmar calendar today (matching vouchers / paid reports)
- Line detail uses stored snapshots + `selected_modifiers` + `is_takeaway`; cancelled lines excluded from detail/export

## API

### `GET /api/orders/daily-history?date=YYYY-MM-DD`
Response: list of summary rows + nested items for modal.

### `GET /api/orders/daily-history/export?date=YYYY-MM-DD`
Returns `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` file  
`Content-Disposition: attachment; filename="order-history-YYYY-MM-DD.xlsx"`.

Excel columns (one row per active order line):
| Column | Content |
|--------|---------|
| Order ID | `orders.id` |
| Time | `created_at` formatted |
| Item Details | name + modifiers + `(ပါဆယ်)` when `is_takeaway` |
| Qty | line quantity |
| Total Price | line `subtotal` |

## UI
- Date picker + Load
- Table: Order #, Voucher, Time, Total Amount, View Details
- **Vouchers view:** each voucher row has the same View Details button (including after Cashier, Discount, or Order # / voucher search). The modal loads line items from the existing paid `GET /api/orders/daily-history` for the same date, discount and cashier. A voucher that covers more than one Order # (table settle) lists every order in that voucher. No new write API.
- **Search box:** filter the loaded day list by Order # and/or voucher text (client-side; same day as the date picker). Used to match kitchen slip `Order: #<id>` to the paid invoice.
- Modal: Order #, voucher, line items, modifiers, takeaway badge, line subtotals
- Export to Excel button (uses export endpoint with Bearer token)

## Live refresh (FR-H-LIVE)
- `/order-history` refreshes the **currently selected day/view/filters** silently (no "Loading…" flash, no toast on failure, last good data stays) when:
  - a money-affecting WebSocket event arrives: `order_completed`, `order_cancelled`, `order_updated` with status `paid`/`completed`/`cancelled`, `takeaways_updated` with status `paid`/`cancelled`;
  - the tab becomes visible / window regains focus;
  - the WebSocket reconnects (catches events missed while offline);
  - Myanmar midnight passes — if the date picker still shows the **previous Myanmar day**, it moves to the new Myanmar day and reloads; a deliberately chosen older date is left alone.
- Bursts are debounced (one reload per ~800 ms). Search text, status/discount/view filters and an open detail modal are preserved.
- No API/schema change; implemented by shared `static/live-refresh.js`.

## Related
- `specs/feature-sales-period-reports/` — day aggregates
- `specs/feature-menu-pricing/` — `is_takeaway`
- `specs/feature-priced-modifiers/` — modifiers
