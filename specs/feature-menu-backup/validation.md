# Validation: Menu backup & replace-restore

## Automated (`tests/test_menu_backup.py`)
- [x] FR-B1: GET returns format/version, all live categories/items, excludes soft-deleted and `__system_archived__`
- [x] FR-B1: GET does not change row counts
- [x] FR-B2: POST round-trip restores names/prices/modifiers/links (ids may change; links remapped)
- [x] FR-B2: open (non-paid/cancelled) order → `400`, menu unchanged
- [x] FR-B2: waiter/cashier → `403`; no token → `401`
- [x] FR-B2: bad format / version → `422`
- [x] FR-B2: paid order history rows and totals unchanged after restore
- [x] FR-B4: empty backup clears live menu when no open orders

## Manual
- [ ] Counter: Download backup file; Restore with confirm; after restore menu lists match the file
- [ ] With an open table order, Restore shows the block message and does not change the menu
