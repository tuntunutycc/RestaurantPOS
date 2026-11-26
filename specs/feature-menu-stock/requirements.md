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
- **`track_stock` on/off:** `root` / `admin` only (create / full update)
- **`stock_qty` adjust:** `root` / `admin` / `cashier` via `PATCH /api/menu-items/{id}/stock` when `track_stock` is already true
- Manual set to 0 → mark unavailable; raising qty does **not** auto-enable
- API: fields on `MenuItemResponse`; waiter/cashier show remaining qty when tracking
- UI copy (en/my): “Stock decreases only when the bill is paid (checkout).”
- Counter Menu table: tracked rows show qty input + Save for admin and cashier

## Non-goals
- Stock ledger, purchase orders, multi-location inventory
- Auto-enable when restocking
- Kitchen login role (deferred)
