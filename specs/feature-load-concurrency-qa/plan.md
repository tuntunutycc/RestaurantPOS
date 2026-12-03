# Plan: Phase 5 load & concurrency QA

1. Write `specs/feature-load-concurrency-qa/` (`requirements.md`, `plan.md`,
   `validation.md`).
2. Implement `tests/test_05_load_concurrency.py`:
   - Module-scoped ephemeral Uvicorn launcher (`win32print` + port `9100` stub,
     `DATABASE_URL=sqlite:///{tmp_db}`, `PRINTER_BACKEND=file`,
     `PRINT_QUEUE_DELAY_SECONDS=0`, repo `*.db` snapshot before/after guard).
   - Seed 15 waiters, 3 cashiers, admin/account, tables, categories, dishes,
     modifiers, discounts/taxes, and limited-stock test item.
   - Test 1: 20-client `asyncio.gather` rush-hour shift + p50/p95/p99 latency report
     and `< 500 ms` p95 gate + zero `500` / zero lock errors.
   - Test 2: 10-waiter `asyncio.Barrier` race on `stock_qty = 2`.
   - Test 3: 10-WS fan-out + 30 rapid order/checkout bursts + 3 mid-burst
     disconnects + slow-client isolation check.
   - Test 4: Post-load `PRAGMA integrity_check`, `PRAGMA foreign_key_check`,
     cent-exact financial reconciliation against `/reports/sales` and
     `/reports/daily-sales`, and artifact output at
     `test_artifacts/phase5_load_report.json`.
3. Run `pytest tests/test_05_load_concurrency.py -v -s`; capture any lock, pool,
   latency (>500 ms p95), stock race, or WS stall root causes and fix in backend.
4. Re-run Phases 1–5 (`test_01`..`test_05` + `test_history_access_e2e.py`) together
   until 100% pass.
5. Update `specs/feature-load-concurrency-qa/validation.md` and `CHANGELOG.md`.
