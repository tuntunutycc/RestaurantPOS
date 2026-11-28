# Requirements: Menu stock (cart display + submit decrement)

## Purpose
Optional stock tracking per menu item. Waiter cart **shows** stock held by draft lines; the database **decrements at submit**. Cashier/admin may set qty manually. Cancel after submit does **not** restock.

## Schema
- `MenuItem.track_stock` BOOLEAN NOT NULL DEFAULT FALSE (opt-in)
- `MenuItem.stock_qty` INTEGER NOT NULL DEFAULT 0
- Startup `ALTER TABLE … ADD COLUMN` for existing SQLite DBs
- No stock ledger / move audit in v1

## Behavior
- **Cart (pre-submit) UI:** displayed stock left = `stock_qty − qty in cart` for that item; add blocked when left &lt; qty; remove/qty− restores the display
- **Submit / create gate + decrement:** `assert_stock_for_lines` then `apply_submit_stock` in the same transaction — tracked `stock_qty < qty` → HTTP `400`; on success stock is reduced and WS `menu_item_updated` (and availability toggle if 0)
- **Checkout:** does **not** decrement again (already taken at submit)
- Qty reaches 0 (submit or `PATCH .../stock`) → `is_available=false` + broadcast `menu_item_availability_toggled`
- **Cancel after submit** (line or whole order) does **not** restock — kitchen already got the slip; cashier may raise qty manually if kitchen allows
- **`track_stock` on/off:** `root` / `admin` only (create / full update)
- **`stock_qty` adjust:** `root` / `admin` / `cashier` via `PATCH /api/menu-items/{id}/stock` when `track_stock` is already true (no kitchen role)
- Manual set to 0 → mark unavailable; raising qty does **not** auto-enable
- API: fields on `MenuItemResponse`
- UI copy: cart holds stock until submit; cancel after submit does not restock
- Counter Menu table: tracked rows show qty input + Save for admin and cashier

## Non-goals
- Stock ledger, purchase orders, multi-location inventory
- Server-side cart reservation before submit (display is client-side; DB commit is at submit)
- Restore-on-cancel
- Auto-enable when restocking
- Kitchen login role
