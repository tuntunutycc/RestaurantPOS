# Production Readiness Report — 2026-12-03

Scope: single Windows 11 cashier PC, native venv, `uvicorn main:app --host 0.0.0.0 --port 8000`, USB cashier printer (`pywin32`), LAN kitchen/bar printers, shop LAN that sometimes loses internet.
Mode: **report only**. No product code, schema, or spec behaviour was changed. Everything below was run on a clean checkout of tag `QA-Verified-Checkpoint` (`f705a08`) in `/tmp`, with throwaway SQLite files. The repo `pos.db` and any real `.db` were never opened.

## 1. Verdict

**CONDITIONAL GO — not yet an unconditional Go.**

The money and data core is strong: 6 hard kills (SIGKILL) under load lost nothing and left no half-paid order, role checks held, and the full suite is green on the QA Python version. The conditions are five small, cheap deployment items (Section 3, B1–B5) plus the on-site checklist (Section 6). Do not go live unattended before B1–B5 are closed. A supervised pilot shift on a closed staff Wi-Fi is acceptable now.

| Area | Status |
|------|--------|
| Money totals, checkout validation, double-pay, underpay | Pass |
| Crash durability (process kill) and restart recovery | Pass |
| Role enforcement (waiter / cashier / admin / anonymous) | Pass |
| Dependency vulnerabilities (runtime) | Pass |
| Python / dependency reproducibility | **Blocker (B1, B5)** |
| Backup / restore of `pos.db` | **Blocker (B2)** |
| Startup folder safety + open `/setup` | **Blocker (B3)** |
| PIN brute-force protection | **Blocker unless LAN is closed (B4)** |
| Power-loss durability setting | **Blocker (B6, small)** |
| WebSocket authentication | Accepted risk on closed LAN |
| Real printers, Wi-Fi roam, power cut, shift dry-run | Not run (owner checklist) |

## 2. Evidence

### 2.1 Gate runs (clean clone of `QA-Verified-Checkpoint`, fresh venvs, latest dependencies)

| Run | Python | Result | Time |
|-----|--------|--------|------|
| 1 (with coverage) | 3.11.9 | **2 failed, 1265 passed** | 11 min 26 s |
| 2 (idle machine, no coverage) | 3.11.9 | **2 failed, 1265 passed** (same two) | 9 min 17 s |
| 3 (with coverage) | 3.13.5 | **1267 passed, 0 failed** | 11 min 02 s |
| 4 (no coverage) | 3.13.5 | **1267 passed, 0 failed** | 9 min 17 s |

The two failures reproduce on every Python 3.11.9 run and pass on Python 3.13.5 (with the same latest dependencies, and with the dev venv):

1. `tests/test_04_chaos_audit.py::TestSecurity::test_validation_errors_never_echo_a_500_for_nan_surrogates_or_depth` — a 4000-deep `[[[…` body gets **400** instead of **422** on Python 3.11. Still a client error, never a 500. Benign behaviour difference; the test is stricter than the contract.
2. `tests/test_03_printer_artifacts.py::TestEventLoopStaysResponsive::test_rendering_a_long_burmese_receipt_does_not_freeze_the_loop` — rendering a long Burmese receipt blocked the server event loop for **0.30–1.68 s** (budget 0.25 s) on Python 3.11. During that time every other request (waiters, WebSocket) waits. Not caused by Pillow, FastAPI, Starlette, SQLAlchemy or Uvicorn versions (bisected); it follows the Python version.

Root cause for the "works for me" gap: the system was developed and QA'd on **Python 3.13.5**, but the README tells the Windows installer to use "Python 3.11+".

Coverage: **89.7 %** of 7,166 statements on Python 3.13 (88.8 % on 3.11, where two tests stop early). Weakest: `currency_config.py` 0 % (2 lines), `services/printing/myanmar_shaper.py` 25 %, `services/sqlite_lock.py` 68 %, `services/schema_repair.py` 69 %, `services/printing/backends/escpos_windows.py` 71 % (mocked `win32print`; real spooler never exercised), `database.py` 82 %, `routers/orders.py` 88 %. Playwright UI suites run the server in a subprocess, so UI-driven paths are under-reported.

Flakes: no flaky test found across four runs (the same two tests fail deterministically on 3.11; both 3.13 runs are 1267/1267 with about 8,470 warnings, mostly `datetime.utcnow()` deprecations, see N8). The earlier unexplained stall (Q3) did not recur in any run; the per-test timeout stays in place.

### 2.2 Crash durability (SIGKILL, real file SQLite, 8 waiters + 3 cashiers)

6 kill/restart cycles, 1.5–3.5 s of load each. Totals at the end: **575 acknowledged submits, 190 acknowledged checkouts.**

- `PRAGMA integrity_check` = `ok` and 0 foreign-key violations after every kill.
- 0 acknowledged submits lost, 0 acknowledged checkouts left unpaid.
- 0 paid orders missing payment method / voucher / tender; 0 open orders carrying money fields; 0 orphan order lines; 0 open-order total mismatches.
- 0 occupied tables without an open order; 0 open orders on available tables; 0 duplicate vouchers.
- Server restart (lifespan migrations) succeeded every time; `/api/health` 200; daily sales readable; existing tokens still valid.
- Print slips that were `pending` when the process died (3–10 per kill) were marked `failed` on restart, as designed. **Staff must reprint those kitchen tickets by hand**; nothing reprints automatically.

What this does not prove: a real power cut. See B6.

### 2.3 Money and state probes (temp DB, API level)

| Check | Result |
|-------|--------|
| Cash tender below total | 400 |
| Second checkout of a paid order | 400 |
| Waiter attempts checkout | 403 |
| Cashier creates a user | 403 |
| Waiter lists admin users | 403 |
| Anonymous upload | 401; waiter upload 403 |
| Anonymous request to every API route in OpenAPI | 401/403 everywhere except login, setup status/root, health, and the static pages |
| Second `/api/setup/root` once a root exists | 403 |
| Path traversal (`/images/..%2f…`, `/%2e%2e/main.py`, `/.env`, `/pos.db`, logs) | all 404 |
| CORS | not enabled (same-origin only); preflight is rejected |
| Fractional Kyat | a 3,333 Ks item with 5 % tax gives 3,499.65 Ks; ×3 gives 10,498.95; a 33.33 % discount gives 2,333.22 Ks. Receipts and cash drawer show sub-Kyat amounts (M3, owner decision pending). |

### 2.4 Static and dependency scans

- `pip-audit` on the installed runtime packages: **no known vulnerabilities**. (21 advisories are only in `pip` / `setuptools` inside the venv, not shipped runtime code.)
- `bandit` over the source: **0 High, 2 Medium, 81 Low**. The 2 Medium (`B608` in `main.py:138` and `services/schema_repair.py:42`) build SQL from constants and PRAGMA column names, not user input: false positives. Most Lows are silent `except: pass` around startup migrations in `main.py`; a failed migration step is therefore invisible (see N3).

## 3. Blockers (fix before unattended go-live) — each is small

| # | Finding | Evidence | Fix (owner decision in brackets) | Effort |
|---|---------|----------|----------------------------------|--------|
| **B1** | Tested on Python 3.13.5; README says 3.11+. On 3.11.9 two QA tests fail and a long Burmese receipt freezes the server for up to 1.7 s. | Section 2.1 | Standardise the cashier PC on Python **3.13** and fix the README; later, move receipt rasterising off the event loop. [accept 3.13 as the supported version] | 30 min (docs) |
| **B2** | No `pos.db` backup. Only `clear_sales.py` makes one, and only when you delete sales. One PC, one file; disk failure or a bad update loses all history. | no scheduled backup in repo or README | A daily WAL-safe copy (SQLite backup API, as `clear_sales.py` already does) to a second drive / USB, keep 30 days, plus a documented, tested restore. [where to store the copy] | 0.5 day + 1 restore drill |
| **B3** | `DATABASE_URL` default `sqlite:///./pos.db` resolves against the **process folder**, not the project. Started from another folder (Task Scheduler, shortcut, `cmd` in `C:\`), the app silently creates a new empty DB and `/setup` is open, so **anyone on the LAN can create the root account**. Proven: a fresh DB returned `needs_setup: true` and the anonymous `POST /api/setup/root` returned 200. | Section 2.3, `database.py` | Put an absolute `DATABASE_URL` in `.env`; ship a launcher `.bat` that does `cd /d <project>`; (optional) refuse to start if `pos.db` is missing on a machine that already has a `logs/` folder. [launcher choice] | 1–2 h |
| **B4** | No PIN / password throttling. 300 wrong PINs took 0.63 s with 300 × 401 and the right PIN still worked afterwards; 40 wrong root passwords took 0.24 s with no lockout. All 10,000 PINs fall in about 20 s from any LAN device, giving cashier / waiter / account access. | probe `S1_*` | Lockout policy: e.g. 5 wrong tries → 5 min per source IP + per user, audit-log entry. [policy undecided since 2026-12-02] | 0.5 day |
| **B5** | Dependencies are `>=` with no lock file. The tested dev venv (FastAPI 0.135.1, SQLAlchemy 2.0.48, passlib 1.7.4, Pillow 12.2.0) differs from what a fresh install pulls today (FastAPI 0.165.0, SQLAlchemy 2.1.9, passlib 1.9.5, Pillow 13.0.0). Today's fresh install still passes on 3.13, but the shop PC will get whatever is newest on install day. | Section 2.1 | Commit a pinned `requirements.lock` (or `==` pins) taken from the tested environment, install from it on the PC, re-run pins at each release. | 1 h |
| **B6** | `database.py` sets `PRAGMA synchronous=NORMAL` in WAL mode. After a **power cut or Windows hard reset**, the last few committed transactions (an order a waiter was told was saved, or a payment the cashier just printed) can be rolled back; the DB file itself stays valid. SIGKILL tests cannot show this. | `database.py` lines 35–36 | Use `synchronous=FULL` for the POS (cost: a few ms per write at this load). Add a small UPS on the PC. [accept FULL] | 15 min + test |

## 4. Accepted risks / should-fix (not blocking a closed-LAN pilot)

| # | Finding | Evidence | Note |
|---|---------|----------|------|
| N1 (S2) | `/ws` accepts anyone; an anonymous client received the `menu_item_added` event with price and fields; order events carry `total_amount`, table names. | probe `S2_anonymous_ws` | Read-only live feed of sales on the LAN. Acceptable on a closed staff network; fix with a token on connect. Decision pending. |
| N2 (S3) | JWT secret falls back to a public default, and a short key is padded. **Downgraded:** a token signed with the public default and a random `jti` returned 401, because every token must also match a live server-side session (`jti` in `user_sessions`). The default secret alone cannot forge access. | probe `S3_*`, `auth.py`, `services/sessions.py` | Still set a real `JWT_SECRET_KEY` in `.env` and make the app refuse to start on the default. |
| N3 | Startup migrations swallow all errors (`except: pass`, ~70 sites in `main.py`). A failed `ALTER` would be silent. | bandit B110 | Log at warning level instead of passing. Low. |
| N4 (M4) | `PUT /api/orders/{id}/status` lets a cashier/admin set `completed` with **no payment and no voucher**. In the probe the order became `completed` (HTTP 200), no payment method or voucher, and did not appear in daily sales. The UI never calls it. `routers/reports.py` still counts `paid` and `completed` together, so other reports may differ. | `routers/orders.py` ~1092, probe | Insider-risk path. Reject `completed` unless already paid. Decision pending. |
| N5 (M3) | Totals are Floats with 2 decimals (see 2.3); cash can only be paid in whole Kyat. | probe | Decide whole-Kyat rounding. Needs owner choice before code. |
| N6 | `/docs`, `/redoc` and `/openapi.json` are public. | probe | Information disclosure only. Disable in production. |
| N7 | `logs/printing/print.log` is a plain `FileHandler` with no rotation. | `services/printing/print_log.py` | Grows forever; low. |
| N8 | `datetime.utcnow()` in ~27 files (deprecation warnings on 3.12+). | grep | No behaviour impact today; schedule with tests. |
| N9 | Kitchen slips pending at a crash are not reprinted automatically (2.2). | crash probe | Add to the staff SOP: after any restart, open "Print failed" and tap Retry. |
| N10 | Stock is not restored when an item is cancelled (documented rule). | QA plan G11 | Confirm as intended. |
| N11 | Windows backend `escpos_windows.py` is only tested with a mocked `win32print`; `pywin32` on a real spooler is unverified from this Mac. All runtime dependencies do have Windows `cp311` wheels (checked per package: fastapi, uvicorn[standard] deps, sqlalchemy, pillow, uharfbuzz, freetype-py, openpyxl, pywin32). | wheel check | Covered by the on-site checklist. |

## 5. Windows deployment and operations review

- **Start command:** README uses `--host 0.0.0.0 --port 8000`; the dev snippet adds `--reload` (must **not** be used in production). No launcher, service wrapper or auto-start exists.
- **Auto-start and restart-on-crash:** missing. Recommended: Task Scheduler "at startup" running a `.bat` that `cd`s to the project (fixes B3) and restarts on failure, or NSSM as a service.
- **Time and day:** Myanmar time is a fixed UTC+6:30 offset (`services/myanmar_time.py`), with no `tzdata` dependency, so the Windows timezone does not shift the ledger day. Keep the PC clock correct and disable sleep/hibernate.
- **Network:** give the PC a fixed LAN IP or hostname; allow inbound TCP 8000 in Windows Firewall for the private profile only; keep customer Wi-Fi on a separate network (relevant to B4 and N1).
- **Offline:** Tailwind and Chart.js are vendored under `static/vendor/` and verified by tests, so the UI works with the internet down.
- **HTTPS:** none. Acceptable on a closed LAN; do not publish port 8000 to the internet.
- **Fresh-install smoke:** `tests/test_fresh_install.py` (empty DB, seed root, first login) passed in all runs on both Python versions. A manual Windows run is part of the checklist because this audit ran on macOS.

## 6. Owner on-site checklist (cannot be automated)

Tick each on the real cashier PC before the first paid shift.

**Install**
- [ ] Python 3.13 installed with "Add to PATH"; `pip install -r requirements-windows.txt` (pinned file once B5 is done).
- [ ] `.env` has a long random `JWT_SECRET_KEY` and an absolute `DATABASE_URL` (B3).
- [ ] Root created with `scripts\seed_root.py`; `/setup` shows `needs_setup: false`.
- [ ] Server started by the launcher, not by hand, and starts again after a Windows reboot.
- [ ] Sleep, hibernate and "turn off hard disk" disabled; Windows Update active hours set; fixed LAN IP; firewall rule for 8000 on the private profile.

**Printers**
- [ ] USB cashier receipt prints with correct Myanmar glyphs (Image mode; `print.log` says `shaping=raqm` or `harfbuzz`), the cut is in the right place, and a long receipt does not freeze the screens (B1).
- [ ] Drinks and food LAN printers: each category goes to the right printer; tune `PRINT_QUEUE_DELAY_SECONDS` if a slip goes missing.
- [ ] Unplug a printer / remove paper: the order still saves, the screen warns, and Retry works after reconnecting.

**Devices and network**
- [ ] Tablets and phones: walk the floor on Wi-Fi, drop and rejoin; the cart survives and there is no duplicate order.
- [ ] Reboot the router during an open order; screens recover without a manual refresh.
- [ ] Two tablets on the same table: both see the change live.
- [ ] Pull the internet cable: all screens still load fully styled.

**Power and data**
- [ ] With an open order and a half-finished payment, cut power to the PC. After reboot, tables, orders and today's total are right and the printed receipts match the saved orders (B6).
- [ ] A scheduled backup ran, and a restore on a spare folder reproduces today's totals (B2).
- [ ] After any restart: open "Print failed" and tap Retry for failed kitchen slips (N9).

**Operations**
- [ ] Shift dry-run with 2 waiters + 1 cashier + 1 account user; the cash drawer total equals the daily report to the Kyat.
- [ ] Clear test sales with `scripts\clear_sales.py --yes` (it makes its own backup) before the first real day; delete the backup afterwards.
- [ ] Staff PINs are not 1234 / 0000 / birthdays; only the owner knows the root password.

## 7. Review checklist (per `.cursorrules`)

**Security**
- [x] Anonymous API access limited to login, setup, health and static pages.
- [x] Path traversal, `.env`, `pos.db` and log files are not served.
- [x] No CORS.
- [ ] PIN throttling (B4), WebSocket auth (N1), default JWT secret refusal (N2), setup lock (B3), `/docs` off (N6).
- [x] Runtime dependencies free of known vulnerabilities.

**Roles**
- [x] Waiter cannot check out or list admin users; cashier cannot create users; upload is root/admin only.
- [ ] `completed` without payment is open to cashier/admin (N4).

**Money and data**
- [x] Underpay, double checkout and checkout by the wrong role are refused.
- [x] 575 submits + 190 checkouts across 6 hard kills: no lost acknowledged write, no half-paid order, integrity ok.
- [ ] Power-loss durability (B6) and sub-Kyat rounding (N5) need decisions.

**Edge cases**
- [x] Myanmar day boundary is independent of the Windows timezone.
- [x] Internet-off operation (vendored assets).
- [ ] Python version and dependency versions pinned (B1, B5).
- [ ] Backup and restore proven (B2).

## 8. Suggested order to close the conditions

1. B1 + B5 together: pin Python 3.13 and a lock file (1.5 h), re-run the suite once.
2. B3 launcher + absolute DB path (1–2 h).
3. B6 `synchronous=FULL` (15 min, then re-run `tests/test_05_load_concurrency.py` to confirm latency).
4. B2 backup job and one restore drill (0.5 day).
5. B4 PIN lockout after the owner picks the policy (0.5 day).
6. Run Section 6 on the real PC; then change this verdict to **GO**.

All items except B4, N1, N4 and N5 need no business decision. Each code change follows the SDD flow: spec, schema/contract, tests, review checklist, CHANGELOG.
