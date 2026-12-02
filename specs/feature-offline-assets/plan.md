# Plan: Offline-safe front-end assets

1. Save pinned files: `static/vendor/tailwindcss-3.4.17.js`, `static/vendor/chart-4.6.2.umd.min.js` (byte-identical to what the CDNs served on 2026-12-02).
2. Add `static/vendor/MANIFEST.txt` (name, version, source URL, licence, SHA-256).
3. Point all 10 HTML pages at `/vendor/...` (root-relative, same style as the other scripts).
4. Tests (`tests/test_offline_assets.py`):
   - static scan: no external `src`/`href` in `static/*.html` and no external `<script>` in JS-injected markup.
   - vendor files served 200 + `no-cache` + ETag, and SHA-256 equals the manifest.
   - Playwright: block every non-local request; for each page assert Tailwind loaded, zero visible `.hidden` elements, `Chart` defined on counter/account, no page errors.
5. Docs: `specs/api-reference.md` unaffected (no API change); README note under deployment; CHANGELOG.
6. Regression: `test_static_cache_headers.py`, UI e2e suites, then full `pytest`.
