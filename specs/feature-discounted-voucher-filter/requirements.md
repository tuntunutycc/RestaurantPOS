# Requirements: Discounted voucher filters + cashier on history

## Purpose
Find vouchers that used checkout discount and/or item-level menu discount; always show who checked out.

## Scope
- `GET /api/orders/daily-history` and export accept `discount=all|order|item|any`
- List / detail / Excel expose cashier username
- Excel columns: Cashier, Order Discount, Item Discount Total (plus existing)

## Filter meaning
- `order` — `orders.discount_type` in percentage/amount and `discount_value > 0`
- `item` — any non-cancelled line with `unit_discount_at_sale > 0`
- `any` — either of the above
- `all` — no discount filter (default)

## Non-goals
- Changing discount calculation
- Restoring deleted cashiers beyond snapshot `cashier_name`
