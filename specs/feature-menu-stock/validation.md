# Validation: Menu stock

## Review checklist
- [ ] Roles: admin/root set `track_stock`; admin/root/cashier set `stock_qty`
- [ ] Waiter cannot patch stock
- [ ] Untracked item → 400 on stock patch
- [ ] Qty 0 → unavailable; restock does not auto-enable
- [ ] Cart UI shows stock down on add, up on remove
- [ ] Submit decrements DB; checkout does not decrement again
- [ ] Cashier cancel after submit does not restore stock
- [ ] Existing shops: `track_stock=false` until enabled

## Automated
- [ ] `tests/test_menu_stock.py`
- [ ] `tests/test_menu_stock_qty_rbac.py`
