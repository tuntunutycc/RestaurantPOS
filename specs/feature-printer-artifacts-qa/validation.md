# Validation: Printing pipeline QA (Phase 3)

```bash
pytest tests/test_03_printer_artifacts.py -v
pytest tests/test_01_backend_core.py tests/test_02_ui_click_sync.py tests/test_03_printer_artifacts.py -v   # Phase 2 needs network (CDN)
```

Artifacts for visual inspection: `test_artifacts/receipt_previews/` (`01_dine_in_receipt`, `02_split_bill_receipt`, `03_kitchen_ticket`, `03_kitchen_ticket_58mm`, `04_burmese_long_name_stress`, `04b_burmese_long_name_kitchen_ticket`; each `.png` + `.txt`).

## Review checklist
- [ ] Security: kitchen/bar slips carry no prices; receipt only to the counter printer; test-print stays admin/cashier-scoped (cashier: active cashier printers only)
- [ ] Roles: waiter submits, cashier checks out / retries, admin configures printers and test-prints
- [ ] Edge: offline kitchen / counter (refused, timeout, no route), Windows spooler errors, printer returns → retry, bar missing / inactive, 58 mm paper, 1,250,000-level amounts, long Burmese names + add-ons + notes
- [ ] Money: printing never changes totals; order and payment persist when the printer is offline
- [ ] No repo `.db` file touched; no real socket / spooler call possible

## Evidence
| Date | Check | Result |
|------|-------|--------|
| 2026-12-02 | `tests/test_03_printer_artifacts.py` | **50 passed** |
| 2026-12-02 | Phase 1 + 2 + 3 together | **161 passed** |
| 2026-12-02 | Baseline (before fixes) | event loop blocked 0.85 s by an offline-kitchen probe and 0.47 s by rasterising a tall receipt; long Burmese lines clipped at the paper edge |
| 2026-12-02 | Mutation: wrapping disabled | clip / wrap tests fail (caught) |
| 2026-12-02 | Rest of `pytest tests` (excl. Phase 2/3) | **997 passed** |
