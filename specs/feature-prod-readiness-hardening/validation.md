# Validation: Production Readiness Hardening

## Automated Tests
- `tests/test_prod_readiness_hardening.py`:
  - **B2 Backup & Restore:** WAL-mode online backup via `scripts/backup_db.py`, `PRAGMA integrity_check == "ok"`, pruning backups older than 30 days while keeping <= 30 days and unrelated files, rejecting corrupt backup, and full clean restore to a fresh DB file (`tmp_path`).
  - **B3 Absolute DB Path:** resolving relative `DATABASE_URL`, `POS_DB_PATH`, and default path from `cwd=/tmp` targets `<app_root>` / configured path (never `/tmp/pos.db`); booting Uvicorn from `cwd=/tmp` against a seeded `tmp_path` DB leaves `/setup` closed (`needs_setup=False`) and creates no `/tmp/pos.db`.
  - **B4 Login Lockout (PIN & Password):**
    - 5 failed PIN logins return `401`; 6th attempt (both wrong and valid PIN) returns `429` with `Retry-After` and retry message; resets cleanly after 300s expiry or after a valid login prior to lockout.
    - 5 failed password logins for a `(ip, username)` return `401`; 6th returns `429` with `Retry-After`; resets on expiry or valid login; distinct usernames/IPs remain unaffected.
  - **Integer Kyat Rounding (`ROUND_HALF_UP`):**
    - Half-up boundaries (`0.4 -> 0`, `0.5 -> 1`, `3333 * 5% = 166.65 -> 167`, `3.33 -> 3`, checkout percentage discounts on odd subtotals, proportional table settle splits) produce exact whole Kyat across `OrderItem.subtotal`, `Order.total_amount`, payment parts, `change_amount`, `daily-history`, and all report endpoints with `0.00` drift.
  - **Unpaid `completed` Blocked:** `PUT /api/orders/{id}/status` with `{"status": "completed"}` on an unpaid order (`open`/`dining`/`pending`) returns `400`.
  - **Production Docs Disabled:** when `POS_ENV=production` or `POS_DISABLE_DOCS=1`, `/docs`, `/redoc`, and `/openapi.json` return `404` while `/api/health` returns `200`.
- Full test suite regression gate: `venv/bin/python -m pytest tests/ -v --timeout=240` on Python 3.13.5 passes 100% (`1278 passed, 0 failed` in 811.77s), including Phases 1–5 (`test_01`..`test_05`) and all 11 new tests in `tests/test_prod_readiness_hardening.py`.
- Phase 5 latency re-check with `PRAGMA synchronous=FULL`: `test_05_load_concurrency.py` reports zero errors (`287` rush-hour requests), zero `database is locked`, `drift=0.00`, `integrity_check=ok`, `foreign_key_violations=0`, `p95_flagged=[]`:
  - `order_submit` p95 = `393.87 ms` (`p50=359.16 ms`, `p99=395.59 ms`)
  - `order_checkout` p95 = `404.90 ms` (`p50=71.65 ms`, `p99=415.68 ms`)
  - `reports_sales` p95 = `377.89 ms` (`p50=53.88 ms`, `p99=394.47 ms`)
  - `reports_daily_sales` p95 = `394.94 ms` (`p50=54.66 ms`, `p99=395.31 ms`)
  - `ws_fanout` `http_p95_ms` = `27.19 ms`
- Safety verification: repo `pos.db` SHA-256 hash matches pre-run baseline (`e3fdfecefc3cd2cb2c506ecd626f87af78e02f303c6994db53755398c1ed8370`).

## Review Checklist (Security, Roles, Edge Cases)
- [x] **Security:** 5-attempt / 5-minute (`429`) lockout active on both `/api/auth/login-pin` and `/api/auth/login`; `/docs`, `/redoc`, `/openapi.json` disabled when `POS_ENV=production` or `POS_DISABLE_DOCS=1`; default DB path anchored to app root so `/setup` cannot reappear on CWD shift; backups created safely with SQLite backup API.
- [x] **Roles:** `waiter`/`cashier`/`account` PIN login and `root`/`admin` password login retain strict role separation (`403` cross-role, unaffected by lockout except after 5 failed auth attempts); waiter/cashier/admin cannot mark unpaid orders `completed`.
- [x] **Edge cases:** `Decimal` arithmetic prevents float `x.499999999999` mis-rounding before `ROUND_HALF_UP`; percentage discount rates (e.g. `12.5%`) are not truncated to integer percentages; exact underpay/overpay (`999.99 < 1000`, `10000.01 > 10000`) still rejected `400`; `requirements.txt` pins verified against Windows `win_amd64` `cp313` wheels (no Unix-only pins like `uvloop`).

## Manual On-Site Checks (unchanged, Windows PC)
- Verify Windows Task Scheduler runs `scripts\backup_db.py` daily to external/second drive and perform one test restore on Windows.
- Verify physical USB/LAN printers and shift dry-run per `specs/production-readiness-report-2026-12-03.md` §6.
