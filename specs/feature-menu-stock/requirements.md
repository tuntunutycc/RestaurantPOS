# Requirements: Menu stock (checkout decrement)

## Purpose
Optional stock tracking per menu item. Quantity decreases **only when the bill is paid (checkout)**.

## Schema
- `MenuItem.track_stock` BOOLEAN NOT NULL DEFAULT FALSE (opt-in)
- `MenuItem.stock_qty` INTEGER NOT NULL DEFAULT 0
- Startup `ALTER TABLE … ADD COLUMN` for existing SQLite DBs
- No stock ledger / move audit in v1

## Behavior
- Decrement inside checkout transaction after payment validation, for non-cancelled lines with `track_stock`
- Insufficient stock → HTTP 400; order stays unpaid; no partial decrement
- Qty reaches 0 → `is_available=false` + broadcast `menu_item_availability_toggled`
- Cancel after checkout does **not** restock (v1)
- Pre-checkout cancel needs no stock change
- Admin sets `track_stock` / `stock_qty` on create/update; restock does not auto-enable availability
- API: fields on `MenuItemResponse`; waiter/cashier show remaining qty when tracking
- UI copy (en/my): “Stock decreases only when the bill is paid (checkout).”

## Non-goals
- Stock ledger, purchase orders, multi-location inventory
- Auto-enable when restocking
