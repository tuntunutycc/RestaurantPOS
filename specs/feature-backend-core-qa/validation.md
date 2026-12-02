# Validation: Backend core QA (Phase 1)

```bash
PYTHONPATH=. pytest tests/test_01_backend_core.py -v
```

Groups: `TestAuth`, `TestWaiterIsBlocked`, `TestOrderLifecycle`, `TestPaidOrderLock`, `TestMoney`, `TestStock`, `TestPrinterMocksAreSafe`.

## Review checklist
- [ ] Security: waiter cannot settle/void/edit menu/read store reports; no back door around checkout
- [ ] Roles: waiter / cashier / cashier-without-cancel / admin / anonymous covered
- [ ] Edge: duplicate payment, paid-order lock on every mutating route, >100 % discount, qty ≤ 0, atomic stock failure, unplugged printer

## Evidence
| Date | Suite | Result |
|------|-------|--------|
| 2026-12-02 | `tests/test_01_backend_core.py` | **73 passed** (before the fixes: 9 failed, 6 of them real bugs) |
| 2026-12-02 | Mutation: 3 fixes disabled | 6 tests fail (caught) |
| 2026-12-02 | Full `pytest tests` | **997 passed** |
