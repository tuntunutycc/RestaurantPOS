# Validation: Offline-safe front-end assets

- `pytest tests/test_offline_assets.py -v` -> all green (static scan, vendor integrity, no-internet browser run).
- `pytest tests/test_offline_order_flow.py` -> with the internet blocked, a waiter submits and a cashier checks out through the real screens; the order is paid and a receipt file is written.
- `pytest tests/test_static_cache_headers.py` -> green (vendor files revalidated like other JS).
- UI suites (`test_02_ui_click_sync`, `test_pos_ui_e2e`, `test_live_sync_e2e`, `test_admin_dashboard_tabs_e2e`) -> no regression.
- Full `pytest tests` -> no regression.
- Manual: unplug internet (keep LAN), open `/pin-login`, `/waiter`, `/counter`; styling and charts work.

## Review checklist
- [ ] Security: no remaining third-party runtime hosts; vendored files pinned by SHA-256; licences noted.
- [ ] Roles: no endpoint or role behaviour changed; `/vendor/*` is public static like other assets (no data).
- [ ] Edge cases: cold cache + no internet; stale browser cache of old CDN script (page now references a new URL, so no conflict); Docker image includes `static/vendor`.
- [ ] Contract: no schema / `response_model` / WebSocket changes.
