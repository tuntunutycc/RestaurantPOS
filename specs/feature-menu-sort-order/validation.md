# Validation: Menu sort_order

- [x] `GET /api/menu-items/` returns ascending `sort_order` by default
- [x] `?sort=desc` reverses order
- [x] Create without `sort_order` gets `max+1`
- [x] Update `sort_order` changes list position
- [x] Category filter keeps relative order
- [x] Waiter-facing list includes `sort_order` (contract); Admin UI Serial + Asc/Desc

## Review checklist
- [x] Roles unchanged: only admin/root write; waiter/cashier read ordered list
- [x] Money/checkout paths untouched
- [x] No drag-and-drop; no category reorder; no densify rewrite
- [x] Automated tests in `tests/test_menu_sort_order.py`
