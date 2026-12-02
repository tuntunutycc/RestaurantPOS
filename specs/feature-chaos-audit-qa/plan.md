# Plan: Phase 4 chaos audit

1. Contract: add `client_request_id` to `OrderSubmitRequest` (schemas.py) and the
   `submit_requests` table (models.py, created by `create_all`).
2. Backend: `services/submit_idempotency.py` (lookup / record / prune);
   `submit_order` checks the key right after `BEGIN IMMEDIATE`, records it in the
   same transaction as the order.
3. Robustness: `services/validation_errors.py` – safe 422 body, surrogate guard
   middleware, 404 for impossible ids, `OverflowError`/`UnicodeEncodeError` -> 422;
   `MenuItemUpdate` null guards.
4. Frontend: `static/waiter.js` sends one key per distinct cart payload and keeps
   it until the submit succeeds (retry after a lost response reuses it).
5. Tests: `tests/test_04_chaos_audit.py` (shift, fuzz, security, Playwright).
6. Docs: `specs/api-reference.md`, `CHANGELOG.md`.
