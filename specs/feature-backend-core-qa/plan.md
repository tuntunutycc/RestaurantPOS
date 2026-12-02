# Plan: Backend core QA (Phase 1)
1. Spec + contract rules (this folder).
2. `schemas.OrderCheckoutRequest`: percentage > 100 validator (FR-QA-3).
3. `routers/orders.py::update_order_status`: paid-order lock + settlement guard (FR-QA-1/2).
4. `tests/test_01_backend_core.py` (isolated DB, mocked printers).
5. `specs/api-reference.md`, CHANGELOG.
