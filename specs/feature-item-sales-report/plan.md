# Plan: Item-wise sales report

1. Contract: `ItemSalesResponse` / `ItemSalesTrendResponse` in `schemas.py`.
2. API in `routers/reports.py` using paid statuses + non-cancelled lines.
3. Counter Reports UI: date picker, table (item / qty / revenue), click row for trend.
4. Tests: day aggregate + trend + waiter 403.
