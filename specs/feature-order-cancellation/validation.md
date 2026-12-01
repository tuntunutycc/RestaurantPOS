# Validation: Order Cancellation (Item-Level)

```bash
PYTHONPATH=. pytest tests/test_checkout_cancellation.py tests/test_walk_in_takeaway.py -v -k cancel
PYTHONPATH=. pytest -q
```

## Automated

| # | Scenario | Expected |
|---|----------|----------|
| 1 | Cancel dine-in item via `PUT .../items/{id}/status` | Line `cancelled`; table freed when last item **and** no sibling unpaid Order IDs |
| 3 | Cancel takeaway item (`table_id` null) | **200**; line `cancelled`; order auto-cleared from active list |
| 3 | Checkout excludes cancelled lines from total | Net total correct |
| 4 | Partial cancel: Cancelled + Paid history each return all lines | Voided line marked; kept lines present; `cancelled_amount` / grand total still void-only |

## Manual
- [ ] Occupied table → cancel pending item in active-order modal
- [ ] Active takeaway card → same modal → cancel pending item
- [ ] No "Cancel Entire Order" button on waiter or cashier
- [ ] Order History Partial cancel (Paid + Cancelled): see cancelled item with Cancelled by

## Evidence

| Date | Suite | Result |
|------|-------|--------|
| 2026-07-06 | Takeaway item cancel test | See `test_cancel_takeaway_order_item_without_table` |
| 2026-07-06 | Full `pytest -q` | **160 passed** |
