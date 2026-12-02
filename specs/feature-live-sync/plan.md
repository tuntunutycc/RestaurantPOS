# Plan: Live Sync & Time Correctness

Audit 2026-12-02 found four gaps behind "time-related problems" and "screen did not update after an action".

1. Spec + validation tables (this folder)
2. LS-1 Myanmar time display — `myanmarDay.formatDateTime`; Order History + Audit logs; JS/Python parity test
3. LS-2 Static asset revalidation — `Cache-Control: no-cache` for html/js/css; pytest
4. LS-3 Resync after WS reconnect / tab foreground — Counter, Waiter, Table Dashboard; UI e2e
5. LS-4 Counter Dashboard sub-tabs (History/Reports/Insights/Staff/Incentives) refresh on paid/cancelled/midnight; UI e2e
6. Full suite green; CHANGELOG
