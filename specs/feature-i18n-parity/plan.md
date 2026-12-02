# Plan: Myanmar/English dictionary parity

1. Write `tests/test_i18n_parity.py` first and confirm it fails on the old `i18n.js` (22 missing keys + 1 undefined key).
2. Add the Myanmar strings and `cancel_item_confirm` (en + my) to `static/i18n.js`.
3. Re-run the parity test (6 tests) and the Myanmar UI sweeps.
4. CHANGELOG entry; owner reviews wording.
