# Requirements: Offline-safe front-end assets

## Problem
Every page loads Tailwind from `https://cdn.tailwindcss.com` and the dashboards load Chart.js from `https://cdn.jsdelivr.net`. When the shop has LAN but no internet (owner confirmed this happens), pages render as unstyled HTML: every `.hidden` modal/panel is visible, fonts fall back to Times, the PIN page shows its error text, and charts cannot draw. No JS error is raised, so staff just see a "broken" POS.

(Found by the 2026-12-02 no-internet Playwright run; see `specs/qa-next-test-plan-2026-12-02.md` §5.)

## Scope
- Serve the same Tailwind (Play CDN build **3.4.17**) and Chart.js (**4.6.2** UMD min) files from the POS server itself under `static/vendor/`.
- Replace the external `<script src>` in all 10 HTML pages with the local files.
- No change to markup, classes, API, schemas, roles, money logic, or WebSocket events.

## Out of scope
- Replacing the Tailwind browser (JIT) build with a compiled CSS file (possible later; adds a build step).
- Self-hosting fonts (none are loaded from the network).

## Acceptance criteria (Given / When / Then)
1. Given the POS server is reachable but the internet is blocked, when any page loads, then Tailwind is defined and no element carrying class `hidden` is displayed (login, pin-login, waiter, table-dashboard, counter, account, order-history).
2. Given the internet is blocked, when the counter or account dashboard loads, then `window.Chart` is defined.
3. Given any file under `static/`, then no `<script src>` or `<link href>` points to an `http(s)://` host.
4. Given the vendor files, then they are served with `200`, are revalidated (`Cache-Control: no-cache`, ETag/304) like other JS, and match the pinned SHA-256 recorded in `static/vendor/MANIFEST.txt` (guards against accidental edits).
5. Online behaviour is unchanged (existing UI e2e suites still pass).

## Security notes
- Vendored third-party code is pinned by version + SHA-256; updating it is a deliberate change (new file name + manifest update).
- Removing runtime CDN loads also removes a supply-chain / availability dependency.
- Licences: Tailwind CSS (MIT), Chart.js (MIT).
