# Validation: Myanmar/English dictionary parity

- `pytest tests/test_i18n_parity.py -v` -> 6 passed (fails with 22 missing keys on the previous `i18n.js`).
- UI suites that switch to Myanmar still pass; Myanmar sweep shows no raw keys.
- Full `pytest tests` -> no regression.

## Review checklist
- [ ] Security: strings are inserted with `innerText`/escaped helpers already used by the loader; no new HTML in dictionary values (`data-i18n-html` keys untouched).
- [ ] Roles: no behaviour change.
- [ ] Edge cases: emoji in `back_to_cashier`; very long Burmese strings in narrow buttons (390px sweep); `cancel_item_confirm` shown in the cashier confirm dialog.
- [ ] Owner has read the new Myanmar wording.
