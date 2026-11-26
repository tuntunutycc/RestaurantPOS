# Validation: Menu stock

## Review checklist
- [ ] Roles: admin/root set `track_stock`; admin/root/cashier set `stock_qty`
- [ ] Waiter cannot patch stock
- [ ] Untracked item → 400 on stock patch
- [ ] Qty 0 → unavailable; restock does not auto-enable
- [ ] Money formulas unchanged; stock only gates checkout with 400
- [ ] Open unpaid orders do not reduce stock
- [ ] Existing shops: `track_stock=false` until enabled

## Automated
- [ ] `tests/test_menu_stock.py`
- [ ] `tests/test_menu_stock_qty_rbac.py`
