"""Offline-safe assets (spec: feature-offline-assets).

The shop sometimes has LAN but no internet. Every page must therefore load Tailwind and
Chart.js from the POS server itself — a blocked CDN used to leave every `.hidden`
modal/panel visible and the layout unstyled, with no error to tell staff why.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from test_live_refresh_e2e import _login_context
from test_pos_ui_e2e import browser_module, e2e_server  # noqa: F401  (fixtures)

ROOT = Path(__file__).resolve().parent.parent
STATIC = ROOT / "static"
VENDOR = STATIC / "vendor"

# <script ... src="http(s)://..."> and <link ... href="http(s)://...">
_EXTERNAL_TAG = re.compile(
    r"""<(?:script|link)\b[^>]*?\b(?:src|href)\s*=\s*["']\s*(?:https?:)?//""",
    re.IGNORECASE | re.DOTALL,
)
_THIRD_PARTY_HOSTS = ("cdn.tailwindcss.com", "jsdelivr", "unpkg.com", "cdnjs", "googleapis", "gstatic", "bootstrapcdn")


# —— static guarantees (no browser) ——


def test_html_pages_load_no_external_script_or_stylesheet():
    offenders = []
    for page in sorted(STATIC.glob("*.html")):
        if _EXTERNAL_TAG.search(page.read_text(encoding="utf-8")):
            offenders.append(page.name)
    assert not offenders, f"external script/link in: {offenders}"


def test_no_static_file_references_a_third_party_host():
    offenders = []
    for path in sorted(STATIC.glob("*.html")) + sorted(STATIC.glob("*.js")):
        text = path.read_text(encoding="utf-8")
        for host in _THIRD_PARTY_HOSTS:
            if host in text:
                offenders.append(f"{path.name}: {host}")
    assert not offenders, offenders


def _manifest() -> dict[str, str]:
    entries: dict[str, str] = {}
    for line in (VENDOR / "MANIFEST.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        digest, name = line.split("|")[0].split()
        entries[name] = digest
    return entries


def test_vendor_files_match_pinned_checksums():
    manifest = _manifest()
    assert manifest, "MANIFEST.txt lists no files"
    on_disk = {p.name for p in VENDOR.glob("*.js")}
    assert on_disk == set(manifest), "every vendored .js must be listed in MANIFEST.txt (and vice versa)"
    for name, digest in manifest.items():
        assert hashlib.sha256((VENDOR / name).read_bytes()).hexdigest() == digest, f"{name} was modified"


def test_every_vendor_reference_in_html_exists_and_every_vendor_file_is_used():
    referenced: set[str] = set()
    for page in STATIC.glob("*.html"):
        referenced.update(re.findall(r'src="/vendor/([^"]+)"', page.read_text(encoding="utf-8")))
    assert referenced, "no page references /vendor/"
    for name in referenced:
        assert (VENDOR / name).is_file(), f"{name} referenced but missing"
    assert referenced == {p.name for p in VENDOR.glob("*.js")}, "unused vendored file"


def test_vendor_files_are_served_and_revalidated():
    client = TestClient(main.app)
    for name in _manifest():
        first = client.get(f"/vendor/{name}")
        assert first.status_code == 200, name
        assert first.headers.get("cache-control") == "no-cache", name
        assert first.headers.get("etag"), name
        assert len(first.content) > 100_000, name
        again = client.get(f"/vendor/{name}", headers={"If-None-Match": first.headers["etag"]})
        assert again.status_code == 304, name


# —— real browser with the internet blocked ——

PAGES = [
    ("/", None),
    ("/login", None),
    ("/pin-login", None),
    ("/setup", None),
    ("/waiter", "root"),
    ("/table-dashboard", "root"),
    ("/counter", "root"),
    ("/counter", "cashier"),
    ("/account", "account"),
    ("/order-history", "root"),
]

_PROBE = """() => ({
  tailwind: typeof window.tailwind !== 'undefined',
  chart: typeof window.Chart !== 'undefined',
  hiddenShown: Array.from(document.querySelectorAll('.hidden'))
    .filter((el) => getComputedStyle(el).display !== 'none').length,
  hiddenTotal: document.querySelectorAll('.hidden').length,
  font: getComputedStyle(document.body).fontFamily,
})"""

_NEEDS_CHART = {"/counter", "/account"}


def _ensure_account_user(e2e_server) -> None:
    with httpx.Client(base_url=e2e_server["base"], timeout=15.0) as client:
        res = client.post(
            "/api/admin/users",
            headers={"Authorization": f"Bearer {e2e_server['seed']['root_token']}"},
            json={"username": "acct-offline", "role": "account", "pin_code": "3333"},
        )
        assert res.status_code in (200, 201, 400, 409), res.text  # 400/409 = already created


def _context_for(browser, e2e_server, role):
    base = e2e_server["base"]
    if role is None:
        return browser.new_context(viewport={"width": 1280, "height": 800})
    if role == "root":
        return _login_context(browser, base, {"username": "root", "password": "root123"})
    pins = {"cashier": "2222", "account": "3333"}
    return _login_context(browser, base, {"pin": pins[role]}, pin=True)


@pytest.mark.parametrize("path,role", PAGES, ids=[f"{p}-{r or 'anon'}" for p, r in PAGES])
def test_page_is_styled_and_complete_with_internet_blocked(e2e_server, browser_module, path, role):
    _ensure_account_user(e2e_server)
    context = _context_for(browser_module, e2e_server, role)
    attempted_external: list[str] = []

    def guard(route, request):
        if request.url.startswith(e2e_server["base"]):
            route.continue_()
        else:
            attempted_external.append(request.url)
            route.abort()

    context.route("**/*", guard)
    page = context.new_page()
    page_errors: list[str] = []
    page.on("pageerror", lambda exc: page_errors.append(str(exc)))
    page.goto(f"{e2e_server['base']}{path}", wait_until="domcontentloaded")
    page.wait_for_timeout(2000)  # let scripts run and Tailwind's in-browser compiler apply classes
    info = page.evaluate(_PROBE)
    final_path = page.url.replace(e2e_server["base"], "").split("?")[0].rstrip("/") or "/"
    context.close()

    assert attempted_external == [], f"page tried to reach the internet: {attempted_external}"
    assert info["tailwind"], "Tailwind did not load offline"
    assert info["hiddenShown"] == 0, f"{info['hiddenShown']}/{info['hiddenTotal']} `.hidden` elements are visible (unstyled page)"
    assert "Times" not in info["font"], f"browser default font in use: {info['font']}"
    if path in _NEEDS_CHART and final_path == path:  # skip if the page redirected (e.g. role refused)
        assert info["chart"], "Chart.js did not load offline"
    assert page_errors == []
