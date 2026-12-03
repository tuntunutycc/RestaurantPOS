# Feature: Production Readiness Hardening (B1–B6, Integer Kyat Rounding & Audit Quick Wins)

## Goal
Close all six production-readiness blockers (B1–B6) identified in `specs/production-readiness-report-2026-12-03.md`, enforce whole-Kyat integer rounding across backend money computations (`ROUND_HALF_UP`), and land the two audit quick wins before Windows 11 shop deployment.

## Functional & Operational Requirements

### FR-PR1 (B1): Standardize on Python 3.13
- `README.md` and `FULL_DOCUMENTATION_EN.md` specify **Python 3.13** (replacing `3.11+` / `3.10+`) as the supported runtime for Windows 11 native deployment.

### FR-PR2 (B2): Safe Daily SQLite Backup & Restore
- Provide `scripts/backup_db.py` using Python's `sqlite3.Connection.backup()` API (WAL-safe online backup; never raw file copy).
- Back up the configured SQLite database (`--source`, or `database.resolve_sqlite_db_path()`) to `--backup-dir` / `POS_BACKUP_DIR` (default `<repo>/backups/`), with timestamped filenames (`<stem>.backup-YYYYmmdd-HHMMSS.db`).
- Run `PRAGMA integrity_check` against the newly created backup; delete the target and exit non-zero if verification fails.
- Prune old timestamped backups in the backup directory beyond the retention window (`--keep-days` / `POS_BACKUP_KEEP_DAYS`, default `30` days) without deleting unrelated files.
- Provide a verified `--restore` / `restore_sqlite()` path that runs `PRAGMA integrity_check` on the backup before restoring via `sqlite3.Connection.backup()`.
- Document Windows Task Scheduler daily backup and restore instructions in `README.md`.

### FR-PR3 (B3): Fixed / App-Root Database Path Resolution
- `database.py` loads `<app_root>/.env` explicitly and resolves SQLite file paths relative to `Path(__file__).resolve().parent` (`APP_ROOT`) — **never** relative to `os.getcwd()`.
- Support `DATABASE_URL` (absolute URLs unchanged; relative SQLite file URLs resolved against `APP_ROOT`; `:memory:` unchanged) and `POS_DB_PATH` (resolved against `APP_ROOT` if relative; default `<APP_ROOT>/pos.db`).
- Launching or importing the app from any external working directory (e.g. `/tmp`) must still target the configured DB path and must never silently create an empty DB in CWD or expose `/setup` when pointed at a seeded DB.

### FR-PR4 (B4): Login Brute-Force Lockout (`429 Too Many Requests`)
- Server-side lockout applies to:
  - `POST /api/auth/login-pin`: tracked per client IP.
  - `POST /api/auth/login`: tracked per `(client IP, normalized username)`.
- After **5 consecutive failed authentication attempts** (`401`), lock further attempts for that key for **5 minutes (300 seconds)** and return **`429 Too Many Requests`** with a `Retry-After` HTTP header (remaining integer seconds) and a clear retry-after `detail` message.
- On the 6th+ attempt during the lockout window (even with valid credentials), return `429` without issuing a token.
- Reset the failure counter immediately upon a successful login or after the 300-second window expires.
- `static/pin-login.js` surfaces non-401/403 error details (including `429` lockout messages) to the user instead of silently ignoring them.

### FR-PR5 (B5): Pin Runtime Dependencies
- Pin exact package versions (`==`) in `requirements.txt` (and `pywin32` in `requirements-windows.txt`) matching the verified Python 3.13.5 environment, using only cross-platform wheels compatible with Windows `win_amd64` `cp313`.

### FR-PR6 (B6): Power-Loss Durability (`synchronous=FULL`)
- `database.py` sets `PRAGMA synchronous=FULL` (with `PRAGMA journal_mode=WAL` and `PRAGMA busy_timeout=8000`) on SQLite connections so committed orders and payments are durable across power cuts.
- Phase 5 rush-hour load/concurrency latencies remain well within budget.

### FR-PR7: Backend Integer Kyat Rounding (`ROUND_HALF_UP`)
- All computed backend money amounts (unit discounts, unit taxes, modifiers total, line subtotals, order totals, checkout discounts, split-payment parts/shares, change, order history discounts/cancelled totals, and report aggregations) use `Decimal.quantize(Decimal("1"), rounding=ROUND_HALF_UP)` (whole 1 Kyat).
- Percentage discount rates (`order.discount_value` when `discount_type="percentage"`) remain exact percentage numbers (up to 2 decimal places), while the resulting discount Kyat amount is rounded to whole Kyat.
- Payment validation continues to reject exact underpayments / mobile overpayments (e.g. `999.99` on `1000` -> `400`; `10000.01` on `10000` -> `400`).
- `static/waiter.js` and `static/counter.js` align `roundMoney()` to whole Kyat so UI checkout math matches server calculations.
- All orders, payments, change, `item-sales`, `category-sales`, `daily-sales`, and `sales` reports store and reconcile whole Kyat with `0.00` drift.

### FR-PR8: Audit Quick Wins
- **Block Unpaid `completed` Status:** `PUT /api/orders/{order_id}/status` must reject transitions to `completed` when the order is not already `paid` (`400 Bad Request`).
- **Disable Public Docs in Production:** When `POS_ENV=production` (case-insensitive) or `POS_DISABLE_DOCS` is truthy (`1`/`true`/`yes`), FastAPI initializes with `docs_url=None, redoc_url=None, openapi_url=None` so `/docs`, `/redoc`, and `/openapi.json` return `404`. Local dev/test retains docs by default.
