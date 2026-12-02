# Plan: History access for Cashier + Account, per-cashier filter

1. Contract: `HistoryCashierOption` schema; `ORDER_HISTORY_ROLES` += account; api-reference + roles doc.
2. `services/order_history.py`: `cashier_id` filter in `query_daily_orders`; `list_history_cashiers`.
3. `routers/orders.py`: drop admin-only cancelled gate; account lookback check; `cashier_id` on list/vouchers/export; `history-cashiers` route.
4. `static/order-history.{html,js}`, `auth.js` nav, `account.html` link: role guard, status filter for all, cashier dropdown, account date min.
5. Tests (`tests/test_history_access.py`, e2e UI) + update old "cashier 403 on cancelled" assertions.
6. CHANGELOG; cross-update `feature-order-cancellation`, `feature-daily-order-history`, `feature-account-reports`, `docs/user-roles.md`.
