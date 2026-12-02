# Validation: Frontend click / sync QA (Phase 2)

```bash
pytest tests/test_01_backend_core.py tests/test_02_ui_click_sync.py -v   # needs network for the Tailwind / Chart.js CDN
```

Groups (each x desktop + mobile unless noted): `test_00` pages load clean + printer/DB isolation; `test_01` clickability sweeps (login, waiter, counter admin, cashier + table dashboard); `test_02` controls alive after re-render (waiter, admin menu, cashier); `test_03` stuck-disabled recovery; `test_04` no-reload reactivity + DB parity; `test_05` two-client WebSocket sync (1 test).

## Review checklist
- [ ] Security: waiter has no cancel button on a submitted order (asserted); fixes did not widen any role
- [ ] Roles: waiter, cashier, admin sessions each exercised; table dashboard is admin/waiter only
- [ ] Edge: required add-on group, last unit of stock, failed submit / payment / cancel / stock save, bill closed on another device, WS item created / edited / disabled while a cart is open

## Evidence
| Date | Check | Result |
|------|-------|--------|
| 2026-12-02 | `tests/test_02_ui_click_sync.py` | **38 passed** |
| 2026-12-02 | Phase 1 + Phase 2 together | **111 passed** |
| 2026-12-02 | Mutation: each of fixes 1-5 reverted | the matching test fails (caught) |
| 2026-12-02 | Rest of `pytest tests` | **997 passed** |
