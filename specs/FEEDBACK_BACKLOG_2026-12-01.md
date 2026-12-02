# Feedback Backlog — 2026-12-01

Owner notes from product/ops feedback. **Do not implement from this file until each item is discussed and scoped** (spec + contract + tests per SDD).

Priority marks from the requester:
- `(**)` = higher urgency / important
- `(*)` = important, install/ops related
- _(no mark)_ = wanted; order TBD in discussion
- **LATER** = explicitly “နောက်အတွက် / ချက်ချင်းမလို”

Status legend: `open` | `partially done` | `needs reproduce` | `deferred`

---

## A. Ops / Install / Lifecycle

| ID | Request | Priority | Status | Notes (understanding) |
|----|---------|----------|--------|------------------------|
| A1 | **Data reset** — reset menu data and/or transaction data | `(**)` | open | Need clarity: wipe sales only vs wipe menu+categories vs full factory reset; who can run (root only?); backup before wipe; soft-delete vs hard delete. Related existing: `scripts/clear_sales.py`. |
| A2 | **Start / Stop** as `.exe` or `.bat` (ညပိတ် / မနက်ဖွင့်) | `(*)` | open | Windows-friendly start/stop for the POS server process (uvicorn). Likely batch wrappers + optional NSSM/service later. |
| A3 | **Installation** as `.exe` or `.bat` | `(*)` | open | One-click/local install path for Windows shop PCs (venv, deps, Chromium?, desktop shortcut). Scope: installer vs “run scripts only”. |

---

## B. Reports / Dashboard / History

| ID | Request | Priority | Status | Notes |
|----|---------|----------|--------|-------|
| B1 | Admin Dashboard **Item Sales** — filter by **month**, not only by day | — | done | `GET /api/reports/item-sales?period=daily|monthly&date=…` + Dashboard period UI (2026-12-01). |
| B2 | **Daily Voucher History** (like Daily Order History) — browse all vouchers | — | done | `GET /api/orders/daily-vouchers` + Order History View=Vouchers (2026-12-01). |
| B3 | Root Dashboard **Today’s Overview** shows **some of yesterday’s money** → evening close mismatch | — | needs reproduce | Likely timezone day boundary (UTC vs Myanmar). Align “today” with Myanmar calendar day used by vouchers. |
| B4 | Early orders sometimes **don’t enter the ledger**; only after 2–3 submits; evening totals wrong | — | needs reproduce | Serious money/consistency risk. Investigate submit/checkout/report timing, WS refresh, and day-boundary. Capture repro steps + DB samples before coding. |

---

## C. Cashier / Admin UI polish

| ID | Request | Priority | Status | Notes |
|----|---------|----------|--------|-------|
| C1 | **Cashier** printer **Test Print** (Admin already has it) | — | done | Counter billing Test Print; cashier may POST test-print for active cashier printers only (2026-12-01). |
| C2 | Admin **Order History** — add **Home / Back** button (browser back works today) | — | done | `← Home` on Order History → `/counter` (cashier → `?tab=cashier`) (2026-12-01). |
| C3 | Cashier **Menu Management** — move **In Stock / Sold Out** action beside **Name** | — | done | Availability switch rendered in Name cell for cashier (2026-12-01). |
| C4 | Menu table — **freeze Serial + Name** columns while scrolling | — | done | Sticky `#` + Name (`menu-col-serial` / `menu-col-name`) (2026-12-01). |
| C5 | Admin — **server date & time setting** button | — | open | Sensitive: OS clock vs app display timezone. Prefer “show server time + sync hint / NTP” over letting POS rewrite Windows clock unless explicitly required. Discuss risk. |
| C6 | Root → Menu Management → Printers → **print test time wrong** | — | needs reproduce | Same clock/timezone family as C5/B3; slip timestamp source must be confirmed (server local vs UTC). |

---

## D. Invoice / Receipt / Kitchen slip content

| ID | Request | Priority | Status | Notes |
|----|---------|----------|--------|-------|
| D1 | Invoice: change label **Location1 → Table1** (wording) | — | done | Receipt label `Location:` → `Table:` (2026-12-01). |
| D2 | Invoice: **Grand Total** bold and **+2 font size** | — | open | Mentioned twice. Image-mode receipt render (Pillow) needs a “emphasis” line style or larger font for grand total. |
| D3 | Invoice at checkout: shows **check-in time**; want **check-out / pay time** | — | done | Receipt `Time:` uses checkout/pay `utcnow` (Myanmar format), not order `created_at` (2026-12-01). |
| D4 | **All Items on One Slip**: show **total item count**, and/or **line numbers** beside each item (kitchen + invoice) | — | done | Combined kitchen + receipt: `Items: N (lines: M)` + `#n` per line (2026-12-01). |
| D5 | Voucher/receipt **cut too high** (blade clips ~½ character) | — | done | `ESC d 6` + `CUT_MARGIN_PX=96` + blank lines; unit-verified in `test_receipt_table_checkout_cut.py` (2026-12-01). Live printer still recommended once on site. |

---

## E. Permissions / Admin config

| ID | Request | Priority | Status | Notes |
|----|---------|----------|--------|-------|
| E1 | Admin User Management — configure **who may cancel orders** (by role and/or specific user) | — | done | `User.can_cancel_orders`; Staff UI checkbox; cancel endpoints enforce (root/admin always) (2026-12-01). |

---

## F. Bugs / data quirks

| ID | Request | Priority | Status | Notes |
|----|---------|----------|--------|-------|
| F1 | Admin Menu Management → **Quick Instruction** tags: after **all delete**, **3 items keep reappearing** | — | done | Seed-once marker; GET no longer re-seeds empty table (2026-12-01). |

---

## G. LATER — Kitchen Organizer (tablet KFC-style board)

**Explicitly deferred** (“နောက်အတွက်… ချက်ချင်းမလို”).

Concept summary (as understood):
- New role/account ~ **kitchen organizer** (not full cashier): no settlement.
- Tablet board instead of (or alongside) paper slips:
  - Colors: free table **green**, ordered **red**, kitchen finished/serving **yellow** (confirm exact state machine in discussion).
  - Sort/view by **Order Number**; show ordered items.
  - Actions: **Served**, **Cancelled**; ability to revisit by order number.
  - Stock qty settable; mark dishes out; when whole order’s dishes are out → sales/state advances.
- Printer mode kept; optional PDF printer as archive while tablet is primary view.

Open design questions for later workshop:
1. New RBAC role vs reuse `waiter`/`admin` with a dedicated `/kitchen-board` page?
2. State model: per-item served vs whole-order served; interaction with existing `item_status` / batch status?
3. Replace kitchen ESC/POS or dual-write (print + board)?
4. Multi-station (food vs drinks) on one board or two?

---

## Suggested discussion order (when we resume)

1. **Money correctness first:** B3, B4 (day boundary + missing early orders).  
2. **Ops:** A1 data reset, A2/A3 start-stop/install.  
3. **Quick UI wins:** C1–C4, C2, D1–D4, F1.  
4. **Config/permissions:** E1, C5/C6 (clock).  
5. **Reports:** B1 month Item Sales, B2 Daily Voucher History.  
6. **Verify D5** on real printer.  
7. **G Kitchen Organizer** as its own feature folder when ready.

---

## Related already-shipped context (do not re-ask)

- Checkout receipt fail → API `warning` + Counter dialog.  
- Chaos/QA suites + recon audit docs under `specs/`.  
- Cut-feed margin patch (D5) awaiting physical confirmation.

---

## Deferred by owner (2026-12-01 evening)

- **G** Kitchen organizer tablet — later  
- **A1** Data reset (menu / transactions) — not now  
- **A2 / A3** Start-Stop / install `.exe` `.bat` — not now  
- **C5** Admin server date/time setting button — not needed  
- **D2** Invoice Grand Total bold / larger font — leave as-is  

## Implementation plan (safe waves) — active

Gates: each item → targeted pytest; every 2 items → paired regression; Wave 7 → full `pytest tests/`.

| Wave | Items | Focus |
|------|-------|--------|
| 1 | B3, B4, C6 | Myanmar day for today-overview + ledger; slip TZ |
| 2 | D1, D3, D5 | Receipt Table label, checkout time, cut verify |
| 3 | C1, C2 | Cashier test-print, Order History back |
| 4 | C3, C4 | Sold-out beside name, freeze Serial+Name |
| 5 | D4, B1 | Line numbers/count, monthly Item Sales |
| 6 | B2, F1 | Daily Voucher History, Quick Instruction seed |
| 7 | E1 | `can_cancel_orders` + full suite |

Decisions locked for implement:
- Paid “today” uses Myanmar day + `voucher_date` (not UTC + `created_at`).
- Slip times use Myanmar offset (same as vouchers), not host-local alone.
- Receipt label `Location:` → `Table:`; Time = checkout/pay moment.
- D4: both line `#n` and total item count on combined kitchen + receipt.
- F1: do not re-seed defaults after intentional empty delete.
- E1: `User.can_cancel_orders` bool; admin toggles; cancel endpoints enforce.

Follow-up (2026-12-01): **system-wide paid money reports** (sales period, item-sales/trend, daily/monthly charts, category, by-cashier/staff/promoted) unified onto Myanmar `voucher_date` via `paid_ledger_*` helpers; hourly day membership = voucher, hour buckets still `created_at`.

_Last captured: 2026-12-01. Implementation complete (waves 1–7 + voucher_date report unify)._
