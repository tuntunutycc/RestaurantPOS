# Plan: Menu stock

1. Columns on `MenuItem` + startup ALTER in `main.py`.
2. Contract fields on create/update/response schemas.
3. `assert_stock_for_lines` + `apply_submit_stock` at create/submit (before commit).
4. Checkout does not decrement (`apply_checkout_stock` no-op).
5. Waiter cart: display `stock_qty − cart qty`; add/remove refreshes badge.
6. `PATCH /menu-items/{id}/stock` for admin + cashier; qty 0 disables.
7. Tests: submit decrement; cancel no restore; checkout unchanged stock; PATCH 0; RBAC.
