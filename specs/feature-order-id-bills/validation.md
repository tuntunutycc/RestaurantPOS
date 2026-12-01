# Validation: Order-ID bills

## Review checklist
- [ ] Two dine-in submits on same table → two Order IDs
- [ ] active-by-table returns a list
- [ ] Table checkout pays all; shared voucher; table available
- [ ] Receipt contains Order # sections + Cashier
- [ ] Single checkout leaves table occupied if sibling unpaid orders remain
- [ ] Cancel last line of one Order ID leaves sibling Order IDs open and table occupied
- [ ] Double-pay / cancel still sound
- [ ] Takeaway append still works

## Automated
- [ ] `tests/test_order_id_bills.py`
- [ ] Updated money / kitchen / tables / cancel-item contracts
