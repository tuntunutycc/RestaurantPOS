# Requirements: Live Sync & Time Correctness

No API / schema change. Frontend + one HTTP header middleware.

## LS-1 Times shown on screen are Myanmar time
- DB/API timestamps are **naive UTC** (`"2026-12-02T03:00:00"`, no `Z`). Browsers parse a bare ISO string as *device-local* time, so on-screen times were wrong on any non-UTC device.
- `window.myanmarDay.formatDateTime(iso)` treats a timestamp without zone designator as UTC and renders **Myanmar wall-clock** (`UTC+06:30`) as `YYYY-MM-DD HH:mm:ss`. Strings that already carry `Z` / `±hh:mm` are honoured. Invalid / empty input → `—` (empty) / original string.
- Used by: Order History (Time column, detail modal), Audit Logs.
- Must agree with server `services/slip_time` / `voucher_date_for` (parity test).

## LS-2 Static assets are always revalidated
- `GET` responses for `.html`, `.js`, `.css` (and the page routes `/counter`, `/waiter`, …) carry `Cache-Control: no-cache` (ETag revalidation → 304 when unchanged). Without it, browsers apply heuristic freshness and shop devices may run old JS for hours/days after a deploy.
- `/api/*` and WebSocket are unchanged.

## LS-3 Resync after missed events
WebSocket events are fire-and-forget; anything broadcast while a device was offline / asleep is lost.
- **Triggers:** WebSocket **re-connect** (not the first connect), and tab becomes **visible** / window **focus** after being hidden ≥ 5 s.
- **Counter:** reload unpaid + takeaway orders; refresh Dashboard overview (if visible) and mark report sub-tabs stale (LS-4).
- **Waiter:** refresh tables + takeaways; reload menu + categories (re-render, drop cart lines for vanished items as in `menu_restored`).
- **Table Dashboard:** refresh grid + open order details.
- Debounced (one resync per ~800 ms); failures are silent (existing connection banner already informs).
- If the socket is not `OPEN` when the tab becomes visible, reconnect immediately instead of waiting for the retry timer.

## LS-4 Counter Dashboard sub-tabs stay current
- Today they load once (`hasLoaded…` flags) and never refresh.
- On money events (`order_completed`, `order_cancelled`, `order_updated` with status paid/completed/cancelled, `takeaways_updated` same), Myanmar midnight, and LS-3 resync: mark History / Reports / Insights / Staff / Incentives **stale**; the currently open sub-tab reloads immediately (debounced), others reload when next opened.
- Inputs (dates, filters) are preserved.

## LS-5 Mixed deploys must not kill the page
Devices may keep an OLD cached HTML (or an older helper script) while `counter.js` / `order-history.js` / `account.js` are new. Newer helpers (`myanmar-day.js`, `resync.js`, `live-refresh.js`) would then be missing and the first `window.myanmarDay.todayIso()` threw, halting the script — **every Dashboard tab became unclickable**.
- Each of those three scripts starts with `ensureHelpers()`: if a required helper (or its newest API, e.g. `myanmarDay.formatDateTime`) is missing, fetch `/<helper>.js?_=<now>` synchronously and evaluate it.
- Helpers that are optional (`resync`, `liveRefresh`) stay null-safe at their call sites.
- Hard refresh remains the cleanup for the stale HTML itself.
