# Validation: Phase 5 load & concurrency QA

## Automated checks
- [x] `tests/test_05_load_concurrency.py` passes (`5/5`, `0` errors, `0` `500`s, `0` `database is locked`)
- [x] All endpoints p95 <= `500 ms` locally (`order_submit` `363.9 ms`, `order_checkout` `363.9 ms`, `reports_sales` `347.4 ms`, `reports_daily_sales` `347.7 ms`)
- [x] Stock race (`stock = 2`, 10 concurrent waiters) yields exactly 2 successes, 8 clean rejections (`400`), `stock_qty = 0`, `is_available = False`
- [x] WebSocket 10-client fan-out survives 3 mid-burst disconnects + slow consumer without stalls or server exceptions (`HTTP p95 = 22.0 ms`, stalled-client broadcast eviction `< 1000 ms`)
- [x] Post-load `PRAGMA integrity_check == ok`, `PRAGMA foreign_key_check == []`, `0.00` financial drift (`128` paid orders = `629250.00`)
- [x] Phases 1–5 complete suite passes (`318 passed in 396.50s`: `test_01`, `test_02`, `test_03`, `test_04`, `test_05`, `test_history_access_e2e`)
- [x] Repo `*.db` files completely untouched (`pos.db` unchanged)

## Review checklist (Security, Roles, Concurrency Edge Cases)
- [x] **Roles & auth preserved:** Single-device PIN sessions for `waiter`/`cashier`/`account` and multi-device password sessions for `root`/`admin` unchanged; waiter checkout/report restrictions verified in Phases 1–4.
- [x] **Event-loop safety:** `begin_immediate_async` yields cleanly instead of stalling the Uvicorn loop inside SQLite C `busy_timeout`; exceptions inside write blocks (`create_order`, `submit_order`, `checkout_order`, `checkout_orders_by_table`, `execute_print_job`) immediately roll back uncommitted locks before FastAPI response/exit cleanup.
- [x] **SQLite connection & WAL snapshot hygiene:** File SQLite uses `NullPool` + WAL (`busy_timeout=8000`, `synchronous=NORMAL`); `wait_for_job_terminal`, `execute_print_job`, `enqueue_print_jobs`, `_dispatch_payload`, and `check_routes_health_async` release read snapshots across `await`s.
- [x] **Stock atomicity:** `apply_submit_stock` executes an atomic conditional `UPDATE ... WHERE stock_qty >= qty` inside the write transaction, preventing negative stock across dialects.
- [x] **WebSocket isolation:** `ConnectionManager.broadcast` snapshots connections under `_lock`, sends concurrently with a bounded per-client timeout (`0.25 s`), and evicts dead/stalled sockets without blocking healthy screens or HTTP handlers.
