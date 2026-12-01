# Chaos & Reconciliation Audit Report — 2026-12-01

Principal Chaos, Security & Financial QA. Suite: `tests/test_pos_chaos_audit.py`.  
Isolated temp SQLite only; USB/LAN/Windows spooler mocked; visual print artifacts captured.

## Gate

| Run | Result |
|-----|--------|
| `pytest tests/test_pos_chaos_audit.py -v` | **8 passed, 0 failed, 0 skipped** (~28s) |
| `pytest tests/ -q` (full) | **815 passed, 0 failed, 0 skipped** (~154s) |

## 1. Financial reconciliation (50-order chaotic shift)

| Metric | Value (Ks) |
|--------|------------|
| **Expected** = Σ paid order `total_amount` | **6,364,500.00** |
| **Actual payments applied** = Σ (`cash`+`kpay`+`mmqr`) | **6,364,500.00** |
| **Daily sales report** (`/api/reports/summary/today`) | **6,364,500.00** |
| Drift | **0.00** |
| Paid orders | 45 |
| Cancelled / voided tracked | 10 |

Also verified: `PRAGMA integrity_check = ok`, `PRAGMA foreign_key_check` empty, stock ≥ 0, no orphan `order_items`, historical `menu_item_name_at_sale` survives mid-shift menu edit/delete.

**Capability note:** No table transfer/merge HTTP API exists (OpenAPI asserted). Shift used sibling Order IDs on the same table + checkout instead.

Artifact: `test_artifacts/receipt_previews/shift_reconciliation.json`

## 2. Defects found and fixed

| # | Defect | Fix |
|---|--------|-----|
| 1 | Silent WebSocket drop — no reconnecting UX (chaos offline pillar) | `static/waiter.js`, `static/counter.js` — `#ws-connection-banner` + offline/online toasts |
| 2 | Rage-click Submit / Confirm could race before `disabled` settles | `submitOrderInFlight` in `waiter.js`; `paymentInFlight` in `counter.js` |
| 3 | (Test harness) Account role requires PIN login, not password | Chaos `_auth` uses PIN `3355` for account |
| 4 | (Product contract clarified) Dine-in `order_id` append rejected (`order_id is only valid for takeaway append`) | Shift sim uses sibling Order IDs for dine-in adds |

OpenAPI adversarial fuzz (XSS/SQLi/extremes/Burmese+emoji): **no 500s**, no raw traceback leaks.

Double checkout (3 concurrent PUTs): **exactly one** `200`; others `400`/`409`.

## 3. Visual print previews (human inspection)

Hardware transport mocked; builders + `render_ticket_image` still ran. Inspect:

| Preview | Path |
|---------|------|
| Dine-in receipt | `test_artifacts/receipt_previews/dine_in_receipt.png` (+ `.txt`) |
| Split-bill receipt | `test_artifacts/receipt_previews/split_bill_receipt.png` |
| Kitchen ticket | `test_artifacts/receipt_previews/kitchen_ticket.png` |
| Bar ticket | `test_artifacts/receipt_previews/bar_ticket.png` |
| Long Burmese + high price | `test_artifacts/receipt_previews/burmese_long_name_receipt.png` |
| Mobile DOM/heap sample | `test_artifacts/receipt_previews/mobile_dom_audit.json` |

Folder is gitignored (`test_artifacts/`); regenerate with `pytest tests/test_pos_chaos_audit.py`.

## 4. UI chaos pillars (Playwright)

| Pillar | Result |
|--------|--------|
| Rage-click Submit (3×) | PASS — ≤1 open order |
| Rage-click Confirm Payment | PASS — order paid once |
| Offline → banner/toast → online | PASS |
| Long Burmese + 1,250,000 — no horizontal overflow | PASS |
| Mid-flow reload — no `undefined` / `[object Object]` | PASS |
| 30× cart thrash DOM/heap soft bound | PASS |

## 5. Remaining physical-hardware checks

1. Real LAN:9100 / USB Windows spooler cut & density vs PNG previews  
2. Myanmar glyph fidelity on paper (`image` mode) vs `burmese_long_name_receipt.png`  
3. Offline cable-pull during live receipt queue + Retry  
4. Multi-station simultaneous kitchen+bar+cashier under real spooler latency  

## Sign-off

**Chaos & reconciliation audit: PASS** (zero money drift; adversarial API/UI pillars green; reconnect UX + in-flight locks hardened).
