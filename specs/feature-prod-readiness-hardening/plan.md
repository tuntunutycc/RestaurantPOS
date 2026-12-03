# Plan: Production Readiness Hardening

## Implementation Sequence (SDD)
1. **Specs & Contracts first**
   - `specs/feature-prod-readiness-hardening/{requirements.md,plan.md,validation.md}`
   - Update `specs/tech-stack.md` and `specs/api-reference.md` for integer Kyat rounding, `429` lockout responses, `synchronous=FULL`, fixed DB path, and unpaid `completed` block.

2. **Database Durability & Path Resolution (`database.py`, `.env.example`)**
   - Load `APP_ROOT / ".env"` with `load_dotenv(..., override=False)`.
   - Implement `resolve_database_url()` and `resolve_sqlite_db_path()` anchored at `APP_ROOT = Path(__file__).resolve().parent`.
   - Switch SQLite `PRAGMA synchronous=FULL`.
   - Update `.env.example` to document `POS_DB_PATH`, `POS_BACKUP_DIR`, `POS_ENV`, `POS_DISABLE_DOCS` without relying on a CWD-relative `./pos.db`.

3. **Backup & Restore CLI (`scripts/backup_db.py`, `.gitignore`)**
   - Implement `backup_sqlite()`, `prune_old_backups()`, `restore_sqlite()`, and `main()` CLI using `sqlite3.Connection.backup()` + `PRAGMA integrity_check`.
   - Add `backups/` to `.gitignore`.

4. **Shared Integer Kyat Rounding (`services/money.py`, `routers/orders.py`, `services/order_history.py`, `routers/reports.py`, `routers/analytics.py`, `services/payment_totals.py`, `static/waiter.js`, `static/counter.js`)**
   - Create `services/money.py` with `round_kyat()` and `Decimal`-exact percentage/subtraction helpers.
   - Replace `_round_money()` in `routers/orders.py` and 2-decimal `round(..., 2)` money aggregations across `services/order_history.py`, `routers/reports.py`, `routers/analytics.py`, `services/payment_totals.py`.
   - Preserve exact decimal comparison for incoming tender/mobile boundary checks in `_resolve_checkout_payment` so `999.99 < 1000` and `10000.01 > 10000` continue to reject with `400`.
   - Update `roundMoney` in `static/waiter.js` and `static/counter.js` to whole-Kyat `Math.round`.

5. **Auth Lockout (`services/login_throttle.py`, `routers/auth.py`, `main.py`, `static/pin-login.js`)**
   - Implement thread-safe `LoginThrottle` (5 consecutive failures -> 300 s lockout -> `429 Too Many Requests` + `Retry-After` header; resets on success or TTL expiry).
   - Wire into `POST /api/auth/login-pin` (key `pin:<client_ip>`) and `POST /api/auth/login` (key `pw:<client_ip>:<username>`).
   - Expose clear retry-after error display in `static/pin-login.js`.

6. **Audit Quick Wins (`routers/orders.py`, `main.py`)**
   - In `update_order_status`, reject `normalized_status == "completed"` unless `current_status == "paid"` with `400 Bad Request`.
   - In `main.py`, add `docs_disabled()` helper checking `POS_ENV == "production"` or `POS_DISABLE_DOCS in ("1", "true", "yes")` and pass `docs_url=None, redoc_url=None, openapi_url=None` when enabled.

7. **Docs & Dependency Pinning (`README.md`, `FULL_DOCUMENTATION_EN.md`, `requirements.txt`, `requirements-windows.txt`)**
   - Update Python version guidance to `Python 3.13`.
   - Document daily Task Scheduler backup/restore + production start flags (`POS_ENV=production`).
   - Pin exact `==` versions in `requirements.txt` and `requirements-windows.txt`.

8. **Tests & Gates**
   - Add `tests/test_prod_readiness_hardening.py` covering B2 (backup/WAL/integrity/30-day prune/restore), B3 (CWD `/tmp` import/server launch), B4 (PIN & password 5-fail lockout -> 6th `429`, `Retry-After`, reset on expiry, reset on valid login), integer Kyat `ROUND_HALF_UP` matrix & reconciliation, unpaid `completed` rejection (`400`), and production docs disabled (`404`).
   - Update existing decimal-cent and legacy unpaid-`completed` assertions in `tests/` where intentionally superseded.
   - Verify full pytest suite (`pytest -v`) on Python 3.13.5 + Phase 5 p95 latencies under `synchronous=FULL` + confirm repo `pos.db` SHA-256 unchanged.
   - Update `CHANGELOG.md` and commit cleanly to `chore/prod-readiness-b1-b6`.
