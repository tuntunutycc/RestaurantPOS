# API Reference (Current)

All REST routes use prefix `/api` unless noted. Auth: `Authorization: Bearer <JWT>` except public setup routes.

Role constants: `rbac.py`. Request/response shapes: `schemas.py`.

---

## Setup (public)

| Method | Path | Access | Notes |
|--------|------|--------|-------|
| GET | `/api/setup/status` | Public | `{ needs_setup: bool }` |
| POST | `/api/setup/root` | Public when no root | Creates first root; returns token |

---

## Auth

| Method | Path | Roles | Notes |
|--------|------|-------|-------|
| POST | `/api/auth/login` | `root`, `admin` only | Password; cross-role → `403`. After 5 consecutive failures per `(client IP, username)` → `429` for 5 min (`Retry-After`) |
| POST | `/api/auth/login-pin` | `cashier`, `waiter`, `account` | 4-digit PIN; cross-role → `403`. After 5 consecutive failures per client IP → `429` for 5 min (`Retry-After`) |
| GET | `/api/auth/me` | Authenticated | Validates JWT + session `jti` |
| POST | `/api/auth/change-password` | `root`, `admin` | PIN roles → `403` |

Body: login requests accept optional `device_id` for session binding.

---

## Root admin (`root` only)

| Method | Path |
|--------|------|
| GET | `/api/root/admins` |
| POST | `/api/root/admins` |
| PUT | `/api/root/admins/{user_id}` |
| DELETE | `/api/root/admins/{user_id}` |
| POST | `/api/root/admins/{user_id}/reset-password` |
| GET | `/api/root/audit-logs` | `start_date`/`end_date` are inclusive Myanmar calendar days |

---

## Staff (`ADMIN_PANEL_ROLES`)

| Method | Path | Notes |
|--------|------|-------|
| GET | `/api/admin/users` | Lists staff; includes `pin_code` |
| POST | `/api/admin/users` | `StaffRole` only; `admin`/`root` → `403` |
| PUT | `/api/admin/users/{user_id}` | |
| DELETE | `/api/admin/users/{user_id}` | Soft delete |

**Counter UI payload (`static/counter.js` `#user-form`):** `{ username, role, pin_code }` — PIN required for `cashier`/`waiter`/`account`; no `password` field.

---

## Categories & menu

| Method | Path | Roles |
|--------|------|-------|
| GET | `/api/categories/` | authenticated |
| POST | `/api/categories/` | `root`, `admin` |
| PUT/DELETE | `/api/categories/{category_id}` | `root`, `admin` |
| GET | `/api/menu-items/` | authenticated. Ordered by `sort_order` then `id`. Optional `?sort=asc\|desc` (default `asc`). Optional `?category_id=` |
| POST | `/api/menu-items/` | **`root`, `admin` only** (same input rules as PUT) |
| POST | `/api/menu-items/upload` | **`root`, `admin` only** (price finite, `0 … 1,000,000,000`; name 1–255; category must exist) |
| PUT | `/api/menu-items/{item_id}` | **`root`, `admin` only** (partial update). Money fields finite and `0 … 1,000,000,000`; percentages ≤ 100; name not blank; `category_id` must exist (`404`); an explicit `null` for a required field → `422`. See `specs/feature-menu-price-safety` |
| PATCH | `/api/menu-items/{item_id}/availability` | **`root`, `admin`, `cashier`** — body `{ "is_available": boolean }` |
| PATCH | `/api/menu-items/{item_id}/stock` | **`root`, `admin`, `cashier`** — body `{ "stock_qty": int ≥ 0 }`. Requires `track_stock=true` else `400`. Qty `0` marks unavailable; raising qty does not auto-enable. `track_stock` on/off stays create/PUT admin-only. |
| PUT | `/api/menu-items/{item_id}/toggle-promoted` | `root`, `admin` |
| PUT | `/api/menu-items/{item_id}/toggle-availability` | `root`, `admin` (legacy flip; prefer PATCH) |
| DELETE | `/api/menu-items/{item_id}` | **`root`, `admin` only**. `400` while another (non-deleted) item has an add-on **linked** to it; `detail` names the holders, e.g. `Cannot delete 'Egg' because it is linked as an add-on by: Noodle Soup (id 12), … Remove the link first.` (first 20 listed, then `and N more`). See `specs/feature-linked-addons` |

See `specs/feature-menu-rbac/` for cashier availability-only contract.

**MenuItem fields:** `price`, `discount_price` (legacy), `discount_type`, `discount_value`, `takeaway_price`, `tax_type`, `tax_value`, `track_stock` (default false), `stock_qty` (default 0; meaningful when tracking), `sort_order` (integer serial for Admin/Waiter list order; create omits → `max+1`), `modifiers_config`, etc. Stock is **gated + decremented at submit/create**; Waiter cart shows a local hold; checkout does not decrement again; cancel does not restock (`specs/feature-menu-stock`). Display order: `specs/feature-menu-sort-order`. Dine-in Order IDs / table vouchers: `specs/feature-order-id-bills`.

**Modifiers:** `modifiers_config` = `[{ group, is_required, options: [{ name, price }] }]`. Order lines use `selected_modifiers: [{ name, price, group?, quantity? }]` (`quantity` default 1; money = `sum(price * quantity)`).

**Linked add-ons** (`specs/feature-linked-addons`): an option may carry `linked_menu_item_id` (a main menu item) and `price_override` (`0 … 1,000,000,000`, `null` = follow). Both default to `null`; options without them behave as before. Effective price = `price_override`, else the target's current `price`, else the stored `price` (fallback). On `POST` / `PUT /menu-items`, for a linked option the server: requires the target to exist and not be deleted (`404 Menu item id N not found`) and not be the item itself (`422`); fills a blank `name` with the target's name; **overwrites `price`** with the effective price; refuses `price_override` without a link (`422`) and a duplicate `(group, name)` in an item that has a linked option (`422`). When a target's `price` changes (`PUT`), the stored `price` of options that follow it (no override) is updated in the same transaction and `menu_item_updated` is broadcast for the target **and** each changed item. `POST /menu-items/upload` takes no modifiers. Ordering (`POST /orders/`, `POST /orders/submit`): for a `selected_modifiers` entry matching a linked option by `group` + `name`, the server uses the live effective price (the client's `price` and `linked_menu_item_id` are ignored) and stores `linked_menu_item_id` in the line snapshot; if the target is sold out (`is_available=false`) or missing/soft-deleted → `400` and nothing is saved. Other entries are stored exactly as before (client price, no extra key). `SelectedModifier` responses carry `linked_menu_item_id` (`null` when not linked).

**Counter UI create payload (`static/counter.js` `#form-menu-item`):** sends all `MenuItemCreate` fields including admin-edited `modifiers_config` (empty when no groups). Legacy `#item-discount-price` maps to `discount_price`. Edit mode omits `is_available` so sold-out state is preserved.

---

## Zones & tables (`ADMIN_PANEL_ROLES` for mutations)

| Method | Path | Roles | Notes |
|--------|------|-------|-------|
| GET/POST | `/api/zones` | GET: admin; POST: admin | |
| PUT/DELETE | `/api/zones/{zone_id}` | admin | |
| GET/POST | `/api/tables` | GET/POST: admin | **No pagination** — full list |
| PUT/DELETE | `/api/tables/{table_id}` | admin | |
| GET | `/api/tables/status` | authenticated | All zones + nested tables (**no pagination**) |
| GET | `/api/tables/grid` | authenticated | All zones + table status/active order (**no pagination**) |

**Counter UI table create (`static/counter.js` kanban):** `{ name, zone_id, status: "available" }` — `zone_id` integer from zone column.

See `specs/feature-table-all-view/` for ALL-tab floor grid UX.

---

## Kitchen printers (`ADMIN_PANEL_ROLES`)

| Method | Path | Notes |
|--------|------|-------|
| GET/PUT | `/api/admin/receipt-settings` | Receipt texts `{ shop_name, address, phone, thank_you, footer_note }` (strings; `address` / `footer_note` up to 3 lines separated by `\n`). GET: blank when never set. PUT: every field optional (omitted = unchanged, `""` clears). Each line max 32 characters; `shop_name` / `phone` / `thank_you` one line; control characters removed; violations `422`. Roles `admin` / `root`; others `403`. See `specs/feature-receipt-text/` |
| GET | `/api/admin/menu-backup` | Download live menu JSON (`format=restaurantpos.menu_backup`, `version=1`): categories (excl. `__system_archived__`) + non-deleted items (prices, add-ons / linked ids, promote). Read-only. `Content-Disposition` attachment. Roles `admin` / `root`. See `specs/feature-menu-backup/` |
| POST | `/api/admin/menu-restore` | Body = backup JSON. **Replace** live menu (soft-delete current items, recreate from file; linked ids remapped). Refused with `400` while any non-`paid`/`cancelled` order exists. Bad format/version/refs → `422`. Returns `{ categories_created, items_created, items_retired }`. Broadcasts `menu_restored`. Does not touch sales/orders money. |
| GET/PUT | `/api/admin/kitchen-printers` | Global backend: `file` \| `escpos_network` \| `windows_printer`; `kitchen_slip_mode`: `per_item` \| `combined` (optional on PUT; omitted = unchanged); `kitchen_slip_copies`: integer 1–3, copies of each combined slip (optional on PUT; omitted = unchanged; other values `422`) |
| GET | `/api/admin/windows-printers` | List installed Windows queues (`available`, `printers[]`, `message`) |

## Cashier / terminal printers (dynamic)

| Method | Path | Roles | Notes |
|--------|------|-------|-------|
| GET | `/api/printers` | Admin: all; Checkout: `?role=cashier` | Unified `Printer` rows; includes `windows_printer_name` |
| POST | `/api/printers` | Admin | Create (optional `windows_printer_name`) |
| PUT | `/api/printers/{id}` | Admin | Update |
| DELETE | `/api/printers/{id}` | Admin | Delete |
| GET | `/api/printers/health` | POS order roles | Kitchen route probe; **admin/root** also get `named_printers[]` (active printers only) |
| GET | `/api/printers/{id}/health` | Admin | One printer row: Windows queue / LAN TCP probe (`PrinterNamedHealthItem`) |
| POST | `/api/printers/{id}/test-print` | Admin | Short TEST PRINT slip, sent through that printer's queue; waits for the result. `502` detail may be `{message,hint,error}` |

---

## Orders (`POS_ORDER_ROLES` except checkout)

| Method | Path | Response | Notes |
|--------|------|----------|-------|
| POST | `/api/orders/` | `OrderCreateResponse` | **Legacy** create/append; no batch/kitchen print |
| GET | `/api/orders/` | `list[OrderResponseDetail]` | Optional `status` filter |
| GET | `/api/orders/active-takeaways` | `list[ActiveTakeawayOrderResponse]` | `order_type=takeaway`, not paid/cancelled |
| GET | `/api/orders/tables` | `list[OrderResponseDetail]` | All unpaid dine-in orders (multiple Order IDs per table allowed), sorted by table then id. Takeaways are not listed here — use `GET /api/orders/active-takeaways`. |
| GET | `/api/orders/active-by-table/{table_id}` | `list[OrderResponseDetail]` | All unpaid orders for the table (each dine-in submit = its own Order ID) |
| GET | `/api/orders/daily-history?date=&discount=&status=` | `DailyOrderHistoryResponse` | `status=paid` (default) \| `cancelled` \| `all`. Cancelled/all → every history role (root/admin/cashier/account; waiter `403`). Optional `cashier_id` = checkout cashier (paid) / user who voided a line (cancelled) / either (all). Account: date older than Myanmar today − 89 → `400`. `cancelled` = full voids **and** paid bills with any cancelled line (`cancel_scope` `full`\|`partial`, `cancelled_amount`). **Partial** orders return **all** lines (kept + voided) on paid/cancelled/all so the voided item is visible; full voids still list cancelled lines only. Optional `discount=all\|order\|item\|any` (paid scope). Orders carry `status`, `voucher_no`, cashier/discounts; cancelled lines include `cancelled_by_name` / `cancelled_at`. Roles `ORDER_HISTORY_ROLES` (root, admin, cashier, account). |
| GET | `/api/orders/history-cashiers` | `list[HistoryCashierOption]` | Cashier dropdown source: live cashiers + anyone who checked out/voided. `ORDER_HISTORY_ROLES`. |
| GET | `/api/orders/daily-vouchers?date=&discount=&cashier_id=` | `DailyVoucherHistoryResponse` | Paid vouchers; optional per-cashier filter; account ≤ 90 days. |
| GET | `/api/orders/daily-history/export?date=&discount=&status=&cashier_id=` | `.xlsx` download | Same filters; Time column is Myanmar wall clock (UTC+06:30) |
| — | checkout body rule | `OrderCheckoutRequest` | `discount_type=percentage` with `discount_value > 100` → `422` (FR-QA-3) |
| PUT | `/api/orders/{order_id}/status` | `OrderStatusUpdateResponse` | Legacy path. A `paid`/`completed`/`cancelled` order cannot change status (`400`); `paid` is refused (use checkout, `400`); `completed` on an unpaid order is refused (`400`; must use checkout); `cancelled` needs the cancel permission. See `feature-backend-core-qa` FR-QA-1/2 and `feature-prod-readiness-hardening` FR-PR8 |
| POST | `/api/orders/{order_id}/cancel` | `OrderStatusUpdateResponse` | Whole-order cancel; roles **`root`/`admin`/`cashier`** only (waiter `403`) |
| GET | `/api/orders/{order_id}/details` | `OrderDetailsResponse` | **Full breakdown** + item snapshots |
| PUT | `/api/orders/{order_id}/items/{item_id}/status` | `OrderDetailsResponse` | `pending`/`cooking`/`served` for POS roles; **`cancelled` requires root/admin/cashier** (waiter `403`). Same body as `GET .../details` |
| POST | `/api/orders/submit` | `OrderSubmitResponse` | **Primary** submit. Dine-in always creates a **new** Order ID (no append). Takeaway may append when `order_id` is set. Kitchen slips queued (`warning` = printer offline / not queued). Stock gate: tracked item short → `400`. Optional `client_request_id` (1–64 chars): same key + same payload + same user replays the first result (`200`, same `id`; no new order, kitchen slip, stock use or table change); same key with a different payload → `409`; refused submits do not consume the key (specs/feature-chaos-audit-qa). |

### Checkout (`CHECKOUT_ROLES`: root, admin, cashier)

| Method | Path |
|--------|------|
| POST/PUT | `/api/orders/{order_id}/checkout` | `OrderCheckoutResponse` | Single-order pay. Frees table only if no other unpaid orders remain. `cashier_name` defaults to logged-in username. |
| POST/PUT | `/api/orders/checkout-by-table/{table_id}` | `TableCheckoutResponse` | Pay **all** unpaid orders on the table; one shared `voucher_no`; one combined receipt grouped by Order #. Same payment body as single checkout. |
| POST | `/api/orders/{order_id}/retry-print` | `PrintRetryResponse` | Re-queue the order's `failed` slips; returns at once. Waiter: kitchen slips only. `404` unknown order |
| GET | `/api/orders/{order_id}/print-jobs` | `PrintJobResponse[]` | Every slip recorded for the order |
| GET | `/api/print-jobs/failed?hours=12` | `PrintJobResponse[]` | Retryable failed slips of the last `hours` (1–168), newest first. Waiter: kitchen slips only |

**Checkout body (`OrderCheckoutRequest`):**
- `payment_method` — `cash` \| `kpay` \| `mmqr` \| `split` (optional when amounts are given; case and spaces ignored). `mobile_money` → `422`
- `amount_tendered` — required when paying with one method and no amounts. `cash`: must cover the total (extra = change). `kpay` / `mmqr`: must equal the total (`400` otherwise)
- optional `cash_amount` (cash handed over), `kpay_amount`, `mmqr_amount` (each ≥ 0). `kpay_amount + mmqr_amount` above the total → `400`; the three together below the total → `400`. Applied cash = total − KPay − MMQR; change comes from extra cash only. Stored method = the one method used, or `split`
- `mobile_money_amount` above 0 → `422` (use `kpay_amount` / `mmqr_amount`)
- optional `discount_type` (`percentage`|`amount`), `discount_value`
- `issue_receipt` — bool, default `true`
- `printer_id` — optional cashier printer id
- `cashier_name` — optional free-text label printed on the receipt (blank → omitted / stored null)

**Voucher number:** checkout gives the order `voucher_no` (`YYYYMMDD-NNNN`, Myanmar date, restarts at 0001 every day; see `specs/feature-voucher-number`). Table settle may **share** one voucher across several Order IDs (index is non-unique). `voucher_no` is also in `OrderResponseDetail`, `OrderDetailsResponse` and `DailyOrderHistoryOrder`; `null` before payment and on orders from before the feature. Clients cannot send it. A number clash is retried server-side; after 5 failed attempts checkout answers `503` and the order stays unpaid. **Cashier receipt** prints `Voucher:`, `Cashier:`, and `Order: #<id>` (or `--- Order #<id> ---` sections for multi-order table bills). Order History UI can filter the loaded day by Order # / voucher text.

**Checkout response (`OrderCheckoutResponse`):** same fields as `OrderResponseDetail` (including `cash_amount`, `kpay_amount`, `mmqr_amount`, and `mobile_money_amount` = KPay + MMQR) plus optional `warning` (`Receipt was not printed: <reason>` when the receipt could not be queued or the brief post-queue wait sees the receipt job `failed`). The receipt is sent by the print queue; checkout waits a few seconds for that job’s first outcome. Late/timeout failures remain `failed` print jobs (`GET /api/orders/{id}/print-jobs`, WebSocket `print_job_updated`, Print failed UI). Payment success is always HTTP 200 + `status=paid`; print failures do not roll back checkout.

**Admin printers:** `GET/PUT /api/admin/kitchen-printers` manages global print mode only (`file` \| `escpos_network` \| `windows_printer`). `windows_printer` sends **cashier receipts** to a Windows queue; kitchen/bar keep **LAN** when `Printer.host` is set (else file). Named printers use `/api/printers` CRUD with roles `cashier|kitchen|bar|other` and optional `windows_printer_name`. `GET /api/admin/windows-printers` lists installed queues when `pywin32` is available. Category `food`→kitchen, `drinks`→bar (fallback kitchen). Cashier UI persists selection in `localStorage.selectedCashierPrinterId` and display name in `localStorage.currentCashierName`.

---

## Analytics

| Method | Path | Response | Role notes |
|--------|------|----------|------------|
| GET | `/api/analytics/sales-breakdown` | `SalesBreakdownResponse` | root, admin, account (store-wide); cashier (own checkouts). Waiter → **403** |

**`SalesBreakdownResponse`:**
```json
{
  "today": { "cash": 0, "kpay": 0, "mmqr": 0, "mobile_money": 0, "total": 0 },
  "month": { "cash": 0, "kpay": 0, "mmqr": 0, "mobile_money": 0, "total": 0 }
}
```

Paid/completed orders only. `total == cash + mobile_money`. `mobile_money` is all mobile money: `kpay + mmqr`, plus mobile money recorded before the two were separated (`mobile_money − kpay − mmqr`, shown in the UI as **Mobile (unspecified)** when above 0).

---

## Order contracts (key fields)

### `OrderSubmitRequest`
- `table_id` — **FK to `tables.id`** (not legacy table number)
- `order_type` — `dine_in` \| `takeaway`
- `customer_name` — optional for takeaway
- `order_id` — optional append to existing order
- `items[]` — `{ menu_item_id, quantity, is_takeaway, selected_modifiers, note }`

### `OrderDetailsResponse` / `ActiveTakeawayOrderResponse`
- `order_type`, `table_id`, `customer_name`
- `waiter_name` — resolved from `Order.created_by_id` (order-taking staff)
- `served_by_name` — latest batch `OrderItem.created_by_id` (add-on staff when different)
- `breakdown_subtotal`, `breakdown_discount_total`, `breakdown_tax_total`, `breakdown_grand_total`
- `items[]` → `OrderItemDetailsResponse` with `unit_price_at_sale`, `unit_discount_at_sale`, `unit_tax_at_sale`, `is_takeaway`, per-line `waiter_name`

### `OrderResponseDetail` (list endpoints)
- `waiter_name`, `served_by_name` (same resolution as above)
- Does **not** include order-level `breakdown_*` fields
- `OrderItemDetail` includes `unit_tax_at_sale` only (not full pricing snapshots)

Use **`GET /api/orders/{id}/details`** for waiter active-order modal / cart breakdown.

### Item names on order lines (snapshot-first)
`menu_item_name` of an order line (in `GET /orders/`, `/orders/tables`, `/orders/active-by-table/{id}`, `GET /orders/{id}/details`, the create / submit / checkout responses and `GET /orders/daily-history`) is the name the line was **sold under** (`menu_item_name_at_sale`). Renaming a menu item later does not change it. Only a legacy line without a stored name shows the live menu name, and `[Deleted Item]` when that item is deleted. Shape unchanged. See `specs/feature-snapshot-first-names/`.

---

## Kitchen printers (`ADMIN_PANEL_ROLES`)

| Method | Path | Notes |
|--------|------|-------|
| GET/PUT | `/api/admin/kitchen-printers` | Includes `windows_printer` backend |
| GET | `/api/admin/windows-printers` | Installed Windows queues for cashier setup |

---

## Predefined instructions

| Method | Path | Role notes |
|--------|------|------------|
| GET | `/api/predefined-instructions` | `POS_ORDER_ROLES` |
| POST | `/api/predefined-instructions` | `ADMIN_PANEL_ROLES` |
| DELETE | `/api/predefined-instructions/{instruction_id}` | `ADMIN_PANEL_ROLES` |

Menu items include `category_id`; categories at `GET /api/categories/` — used for client-side category pill filtering (`specs/feature-menu-category-navigation/`).

---

## Reports

| Method | Path | Role notes |
|--------|------|------------|
| GET | `/api/reports/summary/today` | Cashier = own checkout total |
| GET | `/api/reports/sales` | root, admin, account; `period=daily\|monthly` + `date`; tax-aware totals; `total_cash`, `total_kpay`, `total_mmqr`, `total_mobile` (all mobile money) |
| GET | `/api/reports/top-items` | Dashboard roles |
| GET | `/api/reports/item-sales?date=` | Dashboard roles; paid/completed; cancelled lines out; qty + revenue per item |
| GET | `/api/reports/item-sales/trend?menu_item_id=&from_date=&to_date=` | Day-by-day qty + revenue for one item |
| GET | `/api/reports/hourly-trend` | Today's paid/completed orders (`voucher_date`). 24 rows `00:00`–`23:00`, Myanmar hour of checkout `paid_at` (UTC+06:30; legacy rows without `paid_at` use `created_at`), whole Kyat |
| GET | `/api/reports/daily-sales` | Account ≤ 90 days |
| GET | `/api/reports/monthly-sales` | Cashier excluded |
| GET | `/api/reports/category-sales` | |
| GET | `/api/reports/cancellations` | |
| GET | `/api/reports/sales/by-cashier` | root, admin, account; not cashier/waiter. `CashierSalesPointResponse[]`: `user_id`, `username`, `role`, `total_sales`, `order_count`, `cash`, `kpay`, `mmqr`, `mobile_unspecified`. A cashier is the login account that confirmed the payment; `cash + kpay + mmqr + mobile_unspecified == total_sales` |
| GET | `/api/reports/sales/by-order-staff` | root, admin (all); waiter (self); account → 403 |
| GET | `/api/reports/sales/promoted-by-waiter` | root, admin; waiter self |

Query params: `start_date`, `end_date` where applicable.

---

## WebSocket

| Endpoint | Events (non-exhaustive) |
|----------|-------------------------|
| `/ws` | `new_order_batch`, `order_updated`, `order_cancelled`, `takeaways_updated`, `table_status_changed`, `table_grid_updated`, `menu_item_added`, `menu_item_updated`, `menu_item_availability_toggled`, `print_job_updated` (payload = `PrintJobResponse`, sent after every print attempt) |

Payloads are feature-specific; see individual feature specs.

---

## Primary vs legacy paths

| Use case | Preferred endpoint | Legacy |
|----------|-------------------|--------|
| Waiter submit | `POST /api/orders/submit` | `POST /api/orders/` |
| Price breakdown UI | `GET /api/orders/{id}/details` | Derive from list responses |
| Item cancel | `PUT .../items/{id}/status` | `POST .../cancel`, `PUT .../status` |


## Hostile-input guarantees (specs/feature-chaos-audit-qa)

* A request the server rejects for its *content* answers `4xx` with a JSON body, never `500` and never a traceback / SQL text.
* JSON bodies containing an unpaired UTF-16 surrogate escape (`"\ud800"`) → `422 Text contains characters that cannot be stored`.
* A numeric path id longer than 18 digits (cannot exist in SQLite) → `404 Not found`; a number too large for the database in a body / query → `422`.
* `PUT /menu-items/{id}` with `null` for `track_stock`, `stock_qty` or `sort_order` → `422` (like the other non-nullable columns).
* The echoed `input` in a `422` body is truncated (2000 chars, 12 nesting levels) so a huge/deep payload cannot break the error reply.
