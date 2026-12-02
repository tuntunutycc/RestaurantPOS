# Validation: History access for Cashier + Account

```bash
PYTHONPATH=. pytest tests/test_history_access.py tests/test_history_access_e2e.py -v
```

| # | Scenario | Expected |
|---|----------|----------|
| 1 | Cashier `status=cancelled` / `all` (list + export) | `200` (was 403) |
| 2 | Cashier vouchers + orders | `200` |
| 3 | Account list/vouchers/export, date within 90 days | `200`, read-only |
| 4 | Account date older than Myanmar today − 89 | `400` `ACCOUNT_ACCESS_DENIED_DETAIL` (list, vouchers, export); boundary day OK |
| 5 | Waiter on every history route | `403` |
| 6 | `cashier_id=A` paid | only A's checkouts; totals match |
| 7 | `cashier_id=A` vouchers | only A's vouchers; `grand_total` matches |
| 8 | `cashier_id=A&status=cancelled` | only bills where A voided a line (full + partial) |
| 9 | `cashier_id=A&status=all` | union of A's checkouts and A's voids |
| 10 | Unknown `cashier_id` | empty, `order_count=0` |
| 11 | `cashier_id` + discount filter | both applied |
| 12 | Export with `cashier_id` | rows only for that cashier |
| 13 | `GET /history-cashiers` | cashiers + anyone with records; waiter `403`; account/cashier `200` |
| 14 | UI cashier: status filter + cashier dropdown visible, picking a cashier narrows Orders and Vouchers | Pass |
| 15 | UI account: page opens, dropdown works, date `min` set, Home → `/account` | Pass |

## Review checklist
- [ ] Security: waiter 403 everywhere; account bounded to 90 days on all three endpoints; endpoints read-only
- [ ] Roles: cashier/admin/root/account covered by tests; no write route gained a role
- [ ] Edge: unknown/other-role/deleted `cashier_id`; partial cancel in paid bill; midnight boundary day for account

## Evidence
| Date | Suite | Result |
|------|-------|--------|
| 2026-12-02 | `tests/test_history_access.py` (14) + `tests/test_history_access_e2e.py` (2) | **16 passed** |
| 2026-12-02 | Mutations: filter removed / account lookback removed | 8 / 2 tests fail (caught) |
| 2026-12-02 | Full `pytest tests` | **924 passed** |

Side fix: `tests/test_integrity.py` seed now carries `voucher_date` (it only passed before thanks to rows left by other tests).
