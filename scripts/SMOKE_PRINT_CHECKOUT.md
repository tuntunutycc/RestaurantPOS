# Smoke: checkout + print (manual + script)

Run after cashier/print changes. Backend should be `file` for local CI-like checks.

## Automated slice
```bash
PYTHONPATH=. ./venv/bin/python scripts/smoke_print_checkout_audit.py
PYTHONPATH=. ./venv/bin/pytest tests/test_cashier_receipt_printing.py tests/test_print_queue.py -q \
  -k 'receipt or invalid_printer or interrupted or retry or waiter_cannot'
```

## Manual Counter checklist
1. Login cashier → Cashier / Billing → occupied table
2. KPay → discount 10% → tender auto = new total → Confirm enabled
3. Split → KPay high → discount 50% → mobile clamps → Confirm enabled
4. Print Receipt on; printer dropdown valid (no stale deleted id)
5. Cancel one line mid-checkout → grand/tender update → pay OK
6. Admin: create/edit/deactivate/delete cashier printer; inactive id blocks checkout when Print on
7. Network/Windows fail: payment still succeeds; failed slip in Print failed; cashier Retry works; waiter does not reprint receipts

## Known safe behaviors
- Invalid/inactive `printer_id` → **400 before pay**
- Async LAN failure after queue → pay OK, job `failed`, Retry
- `issue_receipt=false` → pay without paper
