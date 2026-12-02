"""LS-2: HTML/JS/CSS are always revalidated; API responses are untouched."""

from __future__ import annotations

from fastapi.testclient import TestClient

import main


def _client() -> TestClient:
    return TestClient(main.app)


def test_page_routes_are_revalidated():
    c = _client()
    for path in ("/counter", "/waiter", "/table-dashboard", "/account", "/order-history", "/login"):
        res = c.get(path)
        assert res.status_code == 200, path
        assert res.headers.get("cache-control") == "no-cache", path


def test_static_js_and_css_are_revalidated_and_have_etag():
    c = _client()
    for path in ("/counter.js", "/waiter.js", "/myanmar-day.js", "/live-refresh.js"):
        res = c.get(path)
        assert res.status_code == 200, path
        assert res.headers.get("cache-control") == "no-cache", path
        assert res.headers.get("etag"), path


def test_unchanged_asset_revalidates_to_304():
    c = _client()
    first = c.get("/myanmar-day.js")
    second = c.get("/myanmar-day.js", headers={"If-None-Match": first.headers["etag"]})
    assert second.status_code == 304
    assert second.headers.get("cache-control") == "no-cache"


def test_api_responses_do_not_get_forced_cache_header():
    # Unknown /api path: JSON 404 from the router (no DB needed) must stay header-free.
    res = _client().get("/api/__no_such_route__")
    assert res.status_code == 404
    assert "cache-control" not in {k.lower() for k in res.headers}
