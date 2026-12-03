# Feature: Phase 5 load, concurrency & SQLite durability QA

## Goal
Verify peak-hour throughput, SQLite write concurrency, WebSocket fan-out stability
(including abrupt disconnects and slow consumers), stock race-condition safety, and
post-load financial + database integrity against an isolated ephemeral Uvicorn
server backed by a temporary SQLite database.

## Test scope (`tests/test_05_load_concurrency.py`)
1. **Rush-hour concurrent shift simulation (20 concurrent clients)**
   - Ephemeral Uvicorn server with a fresh `tmp_path` SQLite DB and mocked
     printers (`PRINTER_BACKEND=file`, `PRINT_QUEUE_DELAY_SECONDS=0`,
     `win32print` + port `9100` stubbed). Never touches any repo `*.db`.
   - `asyncio.gather` with `httpx.AsyncClient`:
     - **15 concurrent waiters** (`waiter-01`..`waiter-15` with distinct sessions)
       submitting dine-in orders, submitting takeaway orders, and appending rounds
       to open takeaway orders (`POST /api/orders/submit`), plus reading status.
     - **3 concurrent cashiers** (`cashier-01`..`cashier-03` with distinct
       sessions) concurrently settling open orders (`PUT /api/orders/{id}/checkout`)
       across cash (with change), KPay, MMQR, split payments, discounts, and
       receipt print queue execution (`issue_receipt=True`).
     - **2 concurrent report clients** polling `GET /api/reports/sales` and
       `GET /api/reports/daily-sales`.
   - Zero `500 Internal Server Error` responses and zero
     `sqlite3.OperationalError: database is locked` errors across responses and
     server logs.
   - Measure and report **p50, p95, p99** response latencies for order creation,
     payment settlement, and report queries; flag and resolve any endpoint with
     local **p95 > 500 ms**.

2. **Limited-stock race condition test**
   - Seed a tracked menu item with `stock_qty = 2`.
   - Warm 10 distinct waiter sessions and fire 10 simultaneous
     `POST /api/orders/submit` (`qty = 1`) requests behind an `asyncio.Barrier`.
   - Exactly **2** succeed (`200`), **8** fail cleanly (`400` or `409`), final
     `stock_qty == 0` (never negative), and `is_available == False`.

3. **Concurrent WebSocket fan-out & slow-client resilience**
   - Connect **10 concurrent WebSocket clients** to `/ws` while firing **30 rapid
     order creations and payment settlements**.
   - Deliberately disconnect **3 WebSocket clients mid-burst** and verify a
     slow/stalled WebSocket consumer cannot stall other listeners or HTTP
     requests; the remaining healthy clients continue receiving live broadcasts
     promptly with zero server errors.

4. **Post-load database & financial integrity check**
   - Run `PRAGMA integrity_check;` (`ok`) and `PRAGMA foreign_key_check;` (`0` rows).
   - Assert `SUM(paid order totals) == SUM(amount_tendered - change_amount) == SUM(payment split columns) == /api/reports/sales == /api/reports/daily-sales` with `0.00` drift.
   - Assert zero negative stock (`stock_qty < 0`) and zero orphaned order/print rows.

## Scope & constraints
- No breaking changes to existing API contracts (`schemas.py` / `response_model`)
  or Phase 1–4 behavioral invariants.
- Any concurrency/performance fix (SQLite pool/WAL, atomic conditional stock
  decrement, non-blocking WebSocket broadcast, print queue transaction boundaries,
  per-request schema DDL avoidance) must preserve single-device PIN auth,
  `BEGIN IMMEDIATE` write serialization, and existing `400` error semantics.
