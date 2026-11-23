# Validation: Menu stock

## Review checklist
- [ ] Roles: only admin panel roles set track/qty; checkout still cashier/admin
- [ ] Money formulas unchanged; stock only gates checkout with 400
- [ ] Open unpaid orders do not reduce stock
- [ ] Zero stock flips availability + WS event
- [ ] Paid cancel does not restock (v1)
- [ ] Existing shops: `track_stock=false` until enabled

## Automated
- [ ] `tests/test_menu_stock.py`
