# Validation: Live Sync & Time Correctness

```bash
PYTHONPATH=. pytest tests/test_myanmar_day_js_parity.py tests/test_static_cache_headers.py \
  tests/test_live_sync_e2e.py tests/test_live_refresh_e2e.py -v
```

| # | Scenario | Expected | Test |
|---|----------|----------|------|
| T1 | `formatDateTime("2026-12-02T03:00:00")` on UTC / Yangon / New York devices | `2026-12-02 09:30:00` everywhere | parity |
| T2 | Value with `Z` / `+06:30` suffix | same instant, Myanmar wall-clock | parity |
| T3 | Order History row time for a bill checked out 03:00 UTC | `09:30` in UI regardless of device TZ | e2e |
| C1 | `GET /counter`, `/waiter`, `/static js/css` | `Cache-Control: no-cache` + ETag | cache |
| C2 | `GET /api/...` | header not forced | cache |
| R1 | Waiter offline → bill closes elsewhere → WS reconnects | table list refreshed without click | e2e |
| R2 | Counter tab hidden ≥ 5 s, bill added meanwhile, tab visible | unpaid list refreshed | e2e |
| R3 | Table Dashboard reconnect | grid refreshed | e2e |
| S1 | Dashboard → Reports open, checkout happens | report totals update without click | e2e |
| S2 | Dashboard → Reports not open, checkout, then open | fresh data (stale flag) | e2e |
| S3 | Cancel of paid order | Insights/Cancellations refresh | e2e |

| X1 | Old cached `/counter` HTML (no helper scripts) + new JS | All Dashboard sub-tabs open, no `pageerror` | `test_admin_dashboard_tabs_e2e.py` |
| X2 | Old `myanmar-day.js` copy (no `formatDateTime`) | helper re-fetched, tabs work | same |
| X3 | Old cached `/order-history` HTML | no `pageerror`, `liveRefresh` available | same |
| X4 | Admin: every main tab + Dashboard sub-tab clickable | opens, no console error | same |

## Manual
- [ ] Phone with non-Myanmar timezone shows Myanmar times in Order History
- [ ] Turn Wi-Fi off 30 s on the Waiter phone, close a bill on Counter, turn Wi-Fi on → tables correct within ~2 s
- [ ] After deploy, normal reload (no hard refresh) picks up new JS

## Evidence
| Date | Suite | Result |
|------|-------|--------|
| 2026-12-02 | `test_live_sync_e2e.py` (12) + `test_live_refresh_e2e.py` (7), repeated 3x | **0 failures** |
| 2026-12-02 | `test_myanmar_day_js_parity.py` (+15 formatDateTime) / `test_static_cache_headers.py` (4) | **passed** |
| 2026-12-02 | Mutation: no-op resync / no stale-mark / naive-as-local parse | **each makes tests fail** |
| 2026-12-02 | Full suite `pytest tests` | **896 passed** |
