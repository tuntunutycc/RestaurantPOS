# Plan: Order-ID bills

1. Submit path: skip open-order lookup for dine-in; always create Order.
2. active-by-table / tables list all unpaid orders.
3. `assign_shared_voucher` + `checkout-by-table` endpoint.
4. Receipt builder: Order # sections + cashier line.
5. Counter/Waiter UI: group by Order #; table settle via checkout-by-table.
6. Tests: `tests/test_order_id_bills.py` + update batch-append assumptions.
