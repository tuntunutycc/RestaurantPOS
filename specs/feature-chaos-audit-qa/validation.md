# Validation: Phase 4 chaos audit

* `pytest tests/test_04_chaos_audit.py -v` -> all green.
* `pytest tests/test_01_backend_core.py tests/test_02_ui_click_sync.py tests/test_03_printer_artifacts.py tests/test_04_chaos_audit.py -v` -> all green.
* Full `pytest tests` -> no regression.
* Reconciliation artefact: `test_artifacts/phase4_shift_reconciliation.json`.

## Review checklist
- [x] Security: SQLi / JWT forgery / traversal / upload extension probes refused; no tracebacks or DB errors in any response body.
- [x] Roles: anonymous refused on every `/api` route except the public list; waiter refused on admin/money routes.
- [x] Money: totals compared in integer cents against an independent Decimal model; every report equals the ledger.
- [x] Idempotency: replay creates no order, ticket, stock use or payment; changed payload with same key is a 409.
- [x] Edge cases: NaN/Infinity, surrogates, 5000-deep JSON, 2 MB bodies, 10**30 numbers, Burmese + emoji.
- [x] Isolation: temp SQLite per test, printers mocked, repo `.db` files untouched.
