# Requirements: Myanmar/English dictionary parity

## Problem
`static/i18n.js` had 183 English keys but only 161 Myanmar keys. 22 keys that the UI actually uses (e.g. `sold_out`, `tax`, `test_print`, `network_offline`, `ws_reconnecting`) had no Myanmar text, so Myanmar-language screens showed English words in the middle of Burmese ones. One more key, `cancel_item_confirm`, was used by `counter.js` but defined in neither language (only the call-site fallback existed).

The loader never shows raw keys (it falls back to English or the markup text), so this was invisible to the other test suites.

## Scope
- Add Myanmar text for the 22 keys and define `cancel_item_confirm` in both languages (English text = the existing call-site fallback).
- Add `tests/test_i18n_parity.py` as a permanent guard.
- UI text only: no API, schema, role, money, or WebSocket change.

## Acceptance criteria
1. Every `en` key exists in `my`; no key exists only in `my`.
2. Every key used via `data-i18n*` attributes in `static/*.html` or `t('key')` / `i18n.t('key')` in `static/*.js` is defined in `en`.
3. No duplicate key inside one language block (JS silently lets the later one win).
4. No blank Myanmar value; no Myanmar value that is an untranslated English copy (allow-list: `deleted_table`, `deleted_user`, which are intentionally identical).
5. Existing Myanmar sweep (no raw keys / no `NaN`/`undefined`) still passes.

## Notes for review
- Myanmar wording follows existing terms in the file (ပါဆယ် = takeaway, ငွေရှင်း = cashier/billing, ပရင်တာ = printer, ပယ်ဖျက် = cancel, အော်ဒါ = order). **Owner should read the 23 new strings once and adjust wording if a shop term differs.**
- Dynamic keys built at runtime cannot be detected by the test; add them to the dictionaries by hand.
