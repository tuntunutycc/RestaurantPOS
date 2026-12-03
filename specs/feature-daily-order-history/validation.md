# Validation: Daily Order History

```bash
PYTHONPATH=. pytest tests/test_daily_order_history.py -v
```

| # | Scenario | Expected |
|---|----------|----------|
| 1 | Paid order on day D listed | Appears with total + items |
| 2 | Open/unpaid order | Not listed |
| 3 | Waiter role | 403 |
| 4 | Export xlsx | 200, spreadsheet content-type, Order ID present |
| 5 | Takeaway line in detail | `is_takeaway` true + modifiers in payload |

## Live refresh (UI e2e — `tests/test_live_refresh_e2e.py`)
| # | Scenario | Expected |
|---|----------|----------|
| L1 | Order History open, another client checks out | New voucher row + totals appear with no click |
| L2 | Search text / open modal while refresh runs | Preserved |
| L3 | Clock passes Myanmar midnight, picker on previous day | Picker moves to new day, reloads |
| L4 | Picker on an older chosen date at midnight | Date unchanged |
| L5 | Refresh request fails | No toast, old rows stay |

## Manual
- [ ] `/order-history` date picker defaults to today
- [ ] View Details modal shows modifiers + ပါဆယ် badge
- [ ] Vouchers view: after a filter, View Details opens the same modal (one section per Order # when the voucher is shared)
- [ ] Export downloads `.xlsx` that opens in Excel

## Evidence

| Date | Suite | Result |
|------|-------|--------|
| 2026-11-15 | `tests/test_daily_order_history.py` | **4 passed** |
