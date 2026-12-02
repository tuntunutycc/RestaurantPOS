# Requirements: Order Cancellation (Item-Level)

## Purpose
**Admin / cashier / root** cancel individual mistaken line items on active (unpaid) orders. Waiters cannot cancel after submit (fraud control: prevents pocketing cash by cancelling billed food).

Whole-order cancellation is achieved by cancelling every line item (or when the last active line is cancelled, the server finalizes `order.status = cancelled`).

## API (item-level — primary)

| Method | Path | Roles | Behavior |
|--------|------|-------|----------|
| `PUT` | `/api/orders/{order_id}/items/{item_id}/status` | `POS_ORDER_ROLES` for `pending`/`cooking`/`served`; **`ORDER_CANCEL_ROLES`** (`root`/`admin`/`cashier`) required when status is `cancelled` | Set `item_status` |

### Server behavior on `cancelled`
1. Reject with `403` if the caller is not admin/cashier/root
2. Set line `item_status = cancelled`
3. Recalculate `order.total_amount` (excludes cancelled lines) unless order is `paid`
4. **Auto-clear:** If **zero non-cancelled items remain** → set `order.status = cancelled`
5. If `table_id` is set → set table `status = available` **only when no sibling unpaid Order IDs remain** on that table (Order-ID bills)
6. If `table_id` is **null** (takeaway) → order drops from `GET /api/orders/active-takeaways`
7. WebSocket: `order_cancelled`, `order_updated`, `table_grid_updated` / `table_status_changed` (dine-in), `takeaways_updated` (takeaway)

## FR-C4: Auto-clear when last active item is cancelled
When admin/cashier cancels items one-by-one and the **last active line** is cancelled:
- Root order transitions to `status = cancelled`
- **Dine-in:** linked table becomes `available` only if no other unpaid open/dining orders remain on that table; otherwise table stays occupied and sibling Order IDs stay on the bill
- **Takeaway:** order is removed from active takeaway lists immediately (API + WebSocket)

## FR-C1: Cashier / admin UX
Cashier billing pane (and admin on Counter) → selected order lines → **Cancel Item** per active line.

## FR-C2: Waiter UX
Waiter **must not** see Cancel Item on submitted order details. Cart edits before **Submit** remain allowed.

## FR-C3: No whole-order cancel button (primary UI)
Staff use item-level cancel. Optional `POST /api/orders/{id}/cancel` stays for API/tests, roles = `ORDER_CANCEL_ROLES` only.

## Cancel audit + history (admin)
- On cancel, set `order_items.cancelled_by_id` + `cancelled_at` (startup ALTER; NULL for older rows → show Unknown)
- `GET /api/orders/daily-history?status=cancelled|all` — all history roles (root/admin/cashier/account; waiter 403) — see `specs/feature-history-access/`; optional `cashier_id` filter
- **`status=cancelled` includes both** fully voided bills (`order.status=cancelled`) **and** paid vouchers that still have one or more cancelled lines (partial cancel). Response adds `cancel_scope` (`full`|`partial`) and `cancelled_amount` (sum of voided line subtotals).
- **Partial cancel line list (paid + cancelled + all filters):** return **all** order lines (kept + voided) in id order so Admin can see which item(s) were cancelled. Voided lines keep `item_status=cancelled` + `cancelled_by_name` / `cancelled_at`. Fully cancelled bills still list voided lines only. Paid bills with no voids stay charged lines only. List/Excel **money totals** unchanged (`total_amount` / `cancelled_amount`; grand total on cancelled filter still sums void money only).
- Order History UI: Status filter (admin) label “Cancelled (full + partial)”; Partial cancel badge; detail marks cancelled lines (Cancelled by)
- Excel export includes Status + Cancelled By

## Related
- `specs/feature-walk-in-takeaway/` — takeaway item cancel (cashier/admin)
- `PUT /api/orders/{order_id}/status` with `cancelled` (legacy; cancel role required)
