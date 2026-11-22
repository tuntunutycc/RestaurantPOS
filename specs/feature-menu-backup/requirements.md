# Requirements: Menu backup & replace-restore (Admin UI)

Status: **Implemented (owner approved A / 1A+2A+3A on 2026-11-22).**

## Problem
After a system update (or accidental wipe), the live menu can be lost or broken. Sales history is already exportable as Excel for audit and does **not** need to be re-imported. The menu does need a one-file backup and a way to put that file back.

## Goal
An `admin` / `root` downloads a full menu backup from Counter, and can restore it later by **replacing** the current live menu. Orders, staff, printers, and sales totals are untouched.

## Decisions (owner)
| Topic | Decision |
|-------|----------|
| Where | Admin UI on Counter (Menu Management) |
| Scope | Full live menu: categories, items, prices, discounts/tax/takeaway, add-ons / linked add-ons, promote / availability |
| Soft-deleted items | **Excluded** from backup |
| Images | Path/URL field only if present; image files are **not** packaged (images unused) |
| Restore mode | **Replace** the live menu with the backup |
| Open / unpaid orders | Restore is **refused** (`400`) while any non-finalized order exists |
| Sales / orders | Not in this feature; Excel Order History remains the audit path |

## Defaults locked in
| # | Default |
|---|---------|
| D1 | Backup format is versioned JSON (`format = "restaurantpos.menu_backup"`, `version = 1`). File download name `menu-backup-YYYYMMDD-HHMMSS.json` |
| D2 | Backup is **read-only**: no INSERT/UPDATE/DELETE. Safe while the POS is running |
| D3 | Restore **soft-deletes** every currently active (non-deleted) menu item, removes empty non-archive categories, then **creates new** categories and items from the file. New primary keys; `linked_menu_item_id` remapped via the backup’s original ids. Paid/cancelled order history keeps its snapshots and FKs to retired rows |
| D4 | System archive category `__system_archived__` is never exported and never deleted |
| D5 | Roles: `ADMIN_PANEL_ROLES` (`admin`, `root`). Waiter / cashier → `403` |
| D6 | After a successful restore, broadcast `menu_restored` so open waiter/cashier screens can reload the menu |
| D7 | Invalid / wrong-format / unknown version file → `422`. Linked target missing from the same file → `422` |

## Functional requirements

### FR-B1: Backup export
- `GET /api/admin/menu-backup` → JSON body matching `MenuBackupPayload`, with `Content-Disposition` attachment.
- Includes every category except `__system_archived__`, and every `MenuItem` with `is_deleted = false`.
- Each item carries: name, price, discount_*, takeaway_price, tax_*, description, image_url, is_available, is_promoted, modifiers_config (incl. link keys), and the **original** `id` / `category_id` (for remapping on restore only).

### FR-B2: Replace restore
- `POST /api/admin/menu-restore` with body `MenuBackupPayload` → `MenuRestoreResponse` (`categories_created`, `items_created`, `items_retired`).
- Pre-check: if any `Order.status` is not in `paid` / `cancelled` → `400` with a clear message; database unchanged.
- Then: soft-delete all active menu items (same fields as normal delete: `is_deleted`, `deleted_at`, `is_available=false`); move soft-deleted rows that still have order lines onto `__system_archived__` when their old category is removed; hard-delete soft-deleted rows with **no** order lines when cleaning empty categories; create categories then items; run linked-add-on normalization with remapped ids.
- One DB transaction: failure rolls back; live menu unchanged.

### FR-B3: Admin UI
- Counter → Menu Management → block **Menu Backup**: **Download backup** and **Restore from file** (file picker, confirm dialog warning that the live menu will be replaced and that open orders must be cleared first).
- Labels in `i18n.js` (en / my). After restore success, reload categories + menu lists on Counter.

### FR-B4: No regression
- Backup never mutates the DB.
- Restore never touches orders, order_items money/snapshots, users, printers, receipt settings, or tables.
- Empty backup (`categories: []`, `items: []`) is allowed and clears the live menu (after the open-order check).

## Out of scope
Sales/order re-import, full `pos.db` copy UI, merge restore, packaging image files, auto-backup on a schedule, restoring soft-deleted items.

## Open questions
None blocking.
