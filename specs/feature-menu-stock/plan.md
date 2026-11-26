# Plan: Menu stock

1. Columns on `MenuItem` + startup ALTER in `main.py`.
2. Contract fields on create/update/response schemas.
3. `services/menu_stock.apply_checkout_stock` called from checkout before commit.
4. Counter form + table Stock column; waiter qty badge; i18n hint.
5. `PATCH /menu-items/{id}/stock` for admin + cashier qty edits (`track_stock` admin-only).
6. Tests: checkout decrement; blocked checkout; untracked; RBAC for stock patch.
