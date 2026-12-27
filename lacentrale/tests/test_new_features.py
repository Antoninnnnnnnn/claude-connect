"""Tests for line_label fix, background key prefetch, proxy DNS cache, slow-exit hedging,
smart 16-hit pagination, /options, /makes-models, optional rate limiting, and native MCP /mcp.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.centrale_client import CentraleClient, CentraleError, PAGE_SIZE
from app.config import Settings
from app.main import create_app
from app.proxy_pool import line_label


class FakeResp:
    def __init__(self, status: int, body: str | dict, *, headers: dict | None = None, size: int = 100):
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {"content-encoding": "gzip"}
        self.download_size = size
        self.cookies: dict[str, str] = {}

    def json(self):
        return self._body if isinstance(self._body, dict) else json.loads(self._body)


# ------------------------------------------------------------------ line_label


@pytest.mark.parametrize(
    ("proxy_url", "expected"),
    [
        (None, "direct"),
        ("", "direct"),
        ("http://user-country-fr-session-6k7yab-time-30:pass@proxy.example:8989", "session-6k7yab"),
        ("http://user-session-abc123:pass@proxy.example:8989", "session-abc123"),
        ("http://user-session-xyz99@proxy.example:8989", "session-xyz99"),
        ("http://user-session-longtoken42-country-fr:secret@rp.gw.io:6060", "session-longtoken42"),
        ("http://user-session-:pass@proxy.example:8989", "proxy.example:8989"),
        ("http://user:pass@proxy.example:8989", "proxy.example:8989"),
        ("http://proxy.example:8989", "http://proxy.example:8989"),
    ],
)
def test_line_label_extracts_session_token_cleanly(proxy_url, expected):
    assert line_label(proxy_url) == expected


# ------------------------------------------------------------------ bootstrap prefetch


def test_bootstrap_prefetches_api_key_in_background_thread(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        API_KEY="test-key",
        CENTRALE_MIN_INTERVAL=0,
        CENTRALE_PREFETCH_KEY_ON_START=True,
        CENTRALE_BROWSER_ENABLED=False,
        CENTRALE_COOKIE_FILE=str(tmp_path / "cookies.json"),
    )
    client = CentraleClient(settings)
    called = threading.Event()

    def fake_resolve():
        called.set()
        with client._lock:
            client._upstream_api_key_cached = "PREFETCHED_KEY_123456789012"
        return "PREFETCHED_KEY_123456789012"

    monkeypatch.setattr(client, "_resolve_upstream_api_key", fake_resolve)
    client.bootstrap()
    assert client._prefetch_thread is not None
    assert client._prefetch_thread.daemon is True
    assert called.wait(timeout=2.0)
    client._prefetch_thread.join(timeout=2.0)
    assert client._upstream_api_key_cached == "PREFETCHED_KEY_123456789012"


def test_bootstrap_prefetch_swallows_errors_without_failing_startup(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        API_KEY="test-key",
        CENTRALE_MIN_INTERVAL=0,
        CENTRALE_PREFETCH_KEY_ON_START=True,
        CENTRALE_BROWSER_ENABLED=False,
        CENTRALE_COOKIE_FILE=str(tmp_path / "cookies.json"),
    )
    client = CentraleClient(settings)
    monkeypatch.setattr(
        client,
        "_resolve_upstream_api_key",
        lambda: (_ for _ in ()).throw(CentraleError("js unavailable")),
    )
    client.bootstrap()
    assert client._prefetch_thread is not None
    client._prefetch_thread.join(timeout=2.0)
    assert client._upstream_api_key_cached is None


def test_bootstrap_skips_prefetch_when_disabled_or_key_set(monkeypatch, tmp_path):
    s_disabled = Settings(
        _env_file=None,
        API_KEY="test-key",
        CENTRALE_PREFETCH_KEY_ON_START=False,
        CENTRALE_BROWSER_ENABLED=False,
        CENTRALE_COOKIE_FILE=str(tmp_path / "c1.json"),
    )
    c1 = CentraleClient(s_disabled)
    monkeypatch.setattr(c1, "_resolve_upstream_api_key", lambda: pytest.fail("must not prefetch"))
    c1.bootstrap()
    assert c1._prefetch_thread is None

    s_preset = Settings(
        _env_file=None,
        API_KEY="test-key",
        CENTRALE_UPSTREAM_API_KEY="PRESET_KEY_1234567890123456",
        CENTRALE_PREFETCH_KEY_ON_START=True,
        CENTRALE_BROWSER_ENABLED=False,
        CENTRALE_COOKIE_FILE=str(tmp_path / "c2.json"),
    )
    c2 = CentraleClient(s_preset)
    monkeypatch.setattr(c2, "_resolve_upstream_api_key", lambda: pytest.fail("must not prefetch"))
    c2.bootstrap()
    assert c2._prefetch_thread is None
    assert c2._upstream_api_key_cached == "PRESET_KEY_1234567890123456"


# ------------------------------------------------------------------ proxy DNS cache


def test_resolve_proxy_caches_dns_and_preserves_credentials(monkeypatch, settings):
    settings.centrale_proxy_dns_ttl = 900.0
    client = CentraleClient(settings)
    lookups: list[str] = []

    def fake_getaddrinfo(host, port, family=0, type=0):
        lookups.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.10", int(port)))]

    monkeypatch.setattr("app.centrale_client.socket.getaddrinfo", fake_getaddrinfo)

    url1 = "http://user-session-aaa-time-30:s3cr3t@rp.proxy.example:6060"
    url2 = "http://user-session-bbb-time-30:s3cr3t@rp.proxy.example:6060"
    assert client._resolve_proxy(url1) == "http://user-session-aaa-time-30:s3cr3t@203.0.113.10:6060"
    assert client._resolve_proxy(url2) == "http://user-session-bbb-time-30:s3cr3t@203.0.113.10:6060"
    assert lookups == ["rp.proxy.example"]
    assert client.cache_stats()["proxy_dns"] == 1


def test_resolve_proxy_skips_ip_literal_and_falls_back_on_error(monkeypatch, settings):
    settings.centrale_proxy_dns_ttl = 900.0
    client = CentraleClient(settings)

    def failing_getaddrinfo(host, port, family=0, type=0):
        raise socket.gaierror("DNS failed")

    monkeypatch.setattr("app.centrale_client.socket.getaddrinfo", failing_getaddrinfo)

    ip_url = "http://user:pass@198.51.100.5:8080"
    assert client._resolve_proxy(ip_url) == ip_url

    host_url = "http://user:pass@unresolvable.invalid:8080"
    assert client._resolve_proxy(host_url) == host_url
    assert client._resolve_proxy(None) is None


def test_resolve_proxy_respects_ttl_zero(monkeypatch, settings):
    settings.centrale_proxy_dns_ttl = 0.0
    client = CentraleClient(settings)
    monkeypatch.setattr(
        "app.centrale_client.socket.getaddrinfo",
        lambda *a, **kw: pytest.fail("must not call getaddrinfo when TTL is 0"),
    )
    url = "http://user:pass@rp.proxy.example:6060"
    assert client._resolve_proxy(url) == url


# ------------------------------------------------------------------ slow-exit hedging


def test_hedging_races_second_proxy_when_primary_is_slow(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        API_KEY="k",
        CENTRALE_MIN_INTERVAL=0,
        CENTRALE_PROXY_LINE_GAP=0,
        CENTRALE_PROXIES=(
            "http://u-session-slow1-time-30:p@198.51.100.1:8080,"
            "http://u-session-fast2-time-30:p@198.51.100.2:8080"
        ),
        CENTRALE_HEDGE_AFTER=0.08,
        CENTRALE_UPSTREAM_API_KEY="TESTKEY12345678901234567890",
        CENTRALE_BROWSER_ENABLED=False,
        CENTRALE_COOKIE_FILE=str(tmp_path / "cookies.json"),
    )
    client = CentraleClient(settings)
    used_proxies: list[str | None] = []
    lock = threading.Lock()
    release_slow = threading.Event()

    def fake_with_proxy(url, proxy, *, kind="search"):
        with lock:
            used_proxies.append(proxy)
            idx = len(used_proxies)
        if idx == 1:
            # Primary hangs well past hedge_after.
            release_slow.wait(timeout=2.0)
            return FakeResp(200, {"source": "primary"})
        return FakeResp(200, {"source": "hedge"})

    monkeypatch.setattr(client, "_recherche_get_with_proxy", fake_with_proxy)

    started = time.monotonic()
    resp = client._recherche_get("https://recherche.lacentrale.fr/v5/search?page=0", kind="search")
    elapsed = time.monotonic() - started
    release_slow.set()

    assert resp.json() == {"source": "hedge"}
    assert elapsed < 0.8, f"hedged call should return quickly, took {elapsed:.2f}s"
    assert len(used_proxies) == 2
    assert used_proxies[0] != used_proxies[1], "hedge must use a different proxy exit"
    assert client.traffic()["hedged"] == 1


def test_hedging_does_not_fire_when_primary_is_fast(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        API_KEY="k",
        CENTRALE_MIN_INTERVAL=0,
        CENTRALE_PROXY_LINE_GAP=0,
        CENTRALE_PROXIES=(
            "http://u-session-fast1-time-30:p@198.51.100.1:8080,"
            "http://u-session-fast2-time-30:p@198.51.100.2:8080"
        ),
        CENTRALE_HEDGE_AFTER=1.0,
        CENTRALE_UPSTREAM_API_KEY="TESTKEY12345678901234567890",
        CENTRALE_BROWSER_ENABLED=False,
        CENTRALE_COOKIE_FILE=str(tmp_path / "cookies.json"),
    )
    client = CentraleClient(settings)
    calls = 0

    def fake_with_proxy(url, proxy, *, kind="search"):
        nonlocal calls
        calls += 1
        return FakeResp(200, {"ok": True})

    monkeypatch.setattr(client, "_recherche_get_with_proxy", fake_with_proxy)
    resp = client._recherche_get("https://recherche.lacentrale.fr/v5/search?page=0", kind="search")
    assert resp.json() == {"ok": True}
    assert calls == 1
    assert client.traffic()["hedged"] == 0


def test_hedging_disabled_when_hedge_after_zero(monkeypatch, tmp_path):
    settings = Settings(
        _env_file=None,
        API_KEY="k",
        CENTRALE_MIN_INTERVAL=0,
        CENTRALE_PROXY_LINE_GAP=0,
        CENTRALE_PROXIES="http://u:p@198.51.100.1:8080,http://u:p@198.51.100.2:8080",
        CENTRALE_HEDGE_AFTER=0,
        CENTRALE_UPSTREAM_API_KEY="TESTKEY12345678901234567890",
        CENTRALE_BROWSER_ENABLED=False,
        CENTRALE_COOKIE_FILE=str(tmp_path / "cookies.json"),
    )
    client = CentraleClient(settings)
    monkeypatch.setattr(
        client,
        "_hedged_recherche_get",
        lambda *a, **kw: pytest.fail("hedging must stay disabled when centrale_hedge_after == 0"),
    )
    monkeypatch.setattr(client, "_recherche_get_with_proxy", lambda *a, **kw: FakeResp(200, {"ok": True}))
    resp = client._recherche_get("https://recherche.lacentrale.fr/v5/search?page=0")
    assert resp.status_code == 200
    assert client.traffic()["hedged"] == 0


# ------------------------------------------------------------------ smart 16-hit pagination


def _make_hits(page_idx: int, count: int) -> list[dict]:
    base = page_idx * 100
    return [
        {
            "item": {
                "reference": f"W{base + i:06d}",
                "price": 10000 + i * 100,
                "vehicle": {"make": "RENAULT", "model": "ZOE", "year": 2021},
            }
        }
        for i in range(count)
    ]


def test_smart_pagination_returns_20_items_when_upstream_returns_16_per_page(monkeypatch, client):
    assert PAGE_SIZE == 24
    assert client.max_fetchable_limit() == 72

    fetched_pages: list[int] = []

    def fake_get(url, *, prime_query=None, direct_first=False, kind="search"):
        qs = parse_qs(urlparse(url).query)
        p = int(qs.get("page", ["0"])[0])
        fetched_pages.append(p)
        return FakeResp(200, {"total": 100, "hits": _make_hits(p, 16)})

    monkeypatch.setattr(client, "_recherche_get", fake_get)

    result = client.search(make="RENAULT", model="ZOE", limit=20)
    assert fetched_pages == [0, 1]
    assert len(result["items"]) == 20
    assert result["pagination"]["returned"] == 20
    assert result["pagination"]["total"] == 100


def test_smart_pagination_stops_on_single_page_when_limit_or_total_reached(monkeypatch, client):
    fetched_pages: list[int] = []

    def fake_get(url, *, prime_query=None, direct_first=False, kind="search"):
        qs = parse_qs(urlparse(url).query)
        p = int(qs.get("page", ["0"])[0])
        fetched_pages.append(p)
        if "PEUGEOT" in url:
            return FakeResp(200, {"total": 7, "hits": _make_hits(p, 7)})
        return FakeResp(200, {"total": 100, "hits": _make_hits(p, 16)})

    monkeypatch.setattr(client, "_recherche_get", fake_get)

    res_small_limit = client.search(make="RENAULT", limit=10)
    assert len(res_small_limit["items"]) == 10
    assert fetched_pages == [0]

    fetched_pages.clear()
    res_small_total = client.search(make="PEUGEOT", limit=20)
    assert len(res_small_total["items"]) == 7
    assert fetched_pages == [0]


def test_smart_pagination_stops_on_empty_page_and_respects_max_pages(monkeypatch, client):
    client.settings.centrale_max_pages_per_search = 3
    fetched_pages: list[int] = []

    def fake_get(url, *, prime_query=None, direct_first=False, kind="search"):
        qs = parse_qs(urlparse(url).query)
        p = int(qs.get("page", ["0"])[0])
        fetched_pages.append(p)
        if "EMPTY" in url:
            return FakeResp(200, {"total": None, "hits": _make_hits(0, 10) if p == 0 else []})
        return FakeResp(200, {"total": 500, "hits": _make_hits(p, 16)})

    monkeypatch.setattr(client, "_recherche_get", fake_get)

    res_empty = client.search(make="EMPTY", limit=40)
    assert len(res_empty["items"]) == 10
    assert fetched_pages == [0, 1]

    fetched_pages.clear()
    res_capped = client.search(make="RENAULT", limit=60)
    assert len(res_capped["items"]) == 48
    assert fetched_pages == [0, 1, 2]


# ------------------------------------------------------------------ /options & /makes-models


def test_options_autocomplete_and_top_options_with_caching(monkeypatch, client):
    calls: list[tuple[str, bool, str]] = []

    def fake_get(url, *, prime_query=None, direct_first=False, kind="search"):
        calls.append((url, direct_first, kind))
        if "/v5/options/" in url:
            return FakeResp(200, {"autocompleteOptions": ["climatisation", "climatic"]})
        return FakeResp(
            200,
            {
                "total": 482,
                "aggs": {
                    "vehicle.topOptions": [
                        {"key": "BLUETOOTH", "count": 267},
                        {"key": "CAMERA_RECUL", "count": 87},
                    ]
                },
            },
        )

    monkeypatch.setattr(client, "_recherche_get", fake_get)

    res_query = client.options(query="clim")
    assert res_query["count"] == 2
    assert res_query["options"] == [
        {"code": "climatisation", "label": "climatisation"},
        {"code": "climatic", "label": "climatic"},
    ]
    assert calls[0][0].endswith("/v5/options/clim")
    assert calls[0][1] is True

    # Repeat call hits cache with zero extra upstream requests.
    res_query_cached = client.options(query="clim")
    assert res_query_cached == res_query
    assert len(calls) == 1

    # Scoped call without query fetches TOP_OPTIONS aggregation.
    res_scoped = client.options(make="RENAULT", model="ZOE")
    assert res_scoped["total"] == 482
    assert [o["code"] for o in res_scoped["options"]] == ["BLUETOOTH", "CAMERA_RECUL"]
    assert res_scoped["options"][1]["label"] == "Camera recul"
    assert len(calls) == 2


def test_makes_models_filters_client_side_and_reuses_cache(monkeypatch, client):
    calls: list[str] = []

    def fake_get(url, *, prime_query=None, direct_first=False, kind="search"):
        calls.append(url)
        return FakeResp(
            200,
            {
                "total": 60000,
                "aggs": {
                    "vehicle.make": [
                        {
                            "key": "RENAULT",
                            "count": 50000,
                            "agg": [
                                {"key": "CLIO", "count": 12000},
                                {"key": "ZOE", "count": 482},
                            ],
                        },
                        {
                            "key": "PEUGEOT",
                            "count": 40000,
                            "agg": [
                                {"key": "208", "count": 9000},
                                {"key": "308", "count": 7000},
                            ],
                        },
                    ]
                },
            },
        )

    monkeypatch.setattr(client, "_recherche_get", fake_get)

    # First query fetches MAKE_MODEL once.
    zoe = client.makes_models(query="zoe")
    assert zoe["count"] == 1
    assert zoe["makes"][0]["make"] == "RENAULT"
    assert zoe["makes"][0]["models"] == [{"model": "ZOE", "count": 482, "make_model": "RENAULT::ZOE"}]
    assert len(calls) == 1
    assert "aggregations=MAKE_MODEL" in calls[0]

    # Different query reuses cached global tree with ZERO upstream requests.
    peugeot = client.makes_models(query="peugeot 208")
    assert peugeot["count"] == 1
    assert peugeot["makes"][0]["models"][0]["make_model"] == "PEUGEOT::208"
    assert len(calls) == 1

    # Make filter also reuses warm global cache with ZERO upstream requests.
    only_renault = client.makes_models(make="renault")
    assert only_renault["count"] == 1
    assert len(only_renault["makes"][0]["models"]) == 2
    assert len(calls) == 1


def test_makes_models_falls_back_cleanly_if_facet_rejected(monkeypatch, client):
    seen_facets: list[str] = []

    def fake_get(url, *, prime_query=None, direct_first=False, kind="search"):
        qs = parse_qs(urlparse(url).query)
        seen_facets.append(qs["aggregations"][0])
        return FakeResp(400, "invalid aggregation")

    monkeypatch.setattr(client, "_recherche_get", fake_get)

    res = client.makes_models(query="zoe")
    assert seen_facets == ["MAKE_MODEL", "MAKE"]
    assert res["makes"] == []
    assert res["count"] == 0


# ------------------------------------------------------------------ REST endpoints + MCP /mcp


def _build_test_api(tmp_path, *, rate_limit: int = 0):
    settings = Settings(
        _env_file=None,
        API_KEY="main-api-key",
        CENTRALE_CONNECTOR_KEY="connector-secret-key",
        CENTRALE_RATE_LIMIT=rate_limit,
        CENTRALE_MIN_INTERVAL=0,
        CENTRALE_BROWSER_ENABLED=False,
        CENTRALE_UPSTREAM_API_KEY="TESTKEY12345678901234567890",
        CENTRALE_COOKIE_FILE=str(tmp_path / "cookies.json"),
    )
    client = CentraleClient(settings)
    client._distance_buckets = {0: "0km", 5: "200km", 50: "50km"}

    def fake_get(url, *, prime_query=None, direct_first=False, kind="search"):
        if "/v5/options/" in url:
            return FakeResp(200, {"autocompleteOptions": ["camera", "camden"]})
        if "/v5/aggregations" in url:
            qs = parse_qs(urlparse(url).query)
            agg = qs.get("aggregations", [""])[0]
            if agg == "MAKE_MODEL":
                return FakeResp(
                    200,
                    {
                        "total": 1000,
                        "aggs": {
                            "vehicle.make": [
                                {"key": "RENAULT", "count": 500, "agg": [{"key": "ZOE", "count": 200}]}
                            ]
                        },
                    },
                )
            if agg == "TOP_OPTIONS":
                return FakeResp(
                    200,
                    {"total": 200, "aggs": {"vehicle.topOptions": [{"key": "GPS", "count": 150}]}},
                )
            return FakeResp(200, {"total": 200, "aggs": {"REGION": [{"key": "FR-IDF", "count": 90}]}})
        if "references=" in url:
            qs = parse_qs(urlparse(url).query)
            refs = qs["references"][0].split(",")
            return FakeResp(
                200,
                {
                    "total": len(refs),
                    "hits": [
                        {
                            "item": {
                                "reference": ref,
                                "price": 9500,
                                "vehicle": {"make": "RENAULT", "model": "ZOE", "year": 2020},
                            }
                        }
                        for ref in refs
                    ],
                },
            )
        return FakeResp(
            200,
            {
                "total": 2,
                "hits": [
                    {
                        "item": {
                            "reference": "E119617689",
                            "price": 8500,
                            "vehicle": {"make": "RENAULT", "model": "ZOE", "year": 2020},
                        }
                    },
                    {
                        "item": {
                            "reference": "W102941021",
                            "price": 10500,
                            "vehicle": {"make": "RENAULT", "model": "ZOE", "year": 2021},
                        }
                    },
                ],
            },
        )

    client._recherche_get = fake_get  # type: ignore[method-assign]
    app = create_app(settings, client)
    return settings, client, TestClient(app)


def test_rest_options_and_makes_models_endpoints(tmp_path):
    settings, _, api = _build_test_api(tmp_path)
    with api:
        assert api.get("/options").status_code == 401
        assert api.get("/makes-models").status_code == 401

        opt_q = api.get("/options", params={"query": "cam"}, headers={"X-API-Key": settings.api_key})
        assert opt_q.status_code == 200
        assert opt_q.json()["ok"] is True
        assert [o["code"] for o in opt_q.json()["data"]["options"]] == ["camera", "camden"]

        opt_top = api.get(
            "/options",
            params={"make": "RENAULT", "model": "ZOE"},
            headers={"X-API-Key": settings.connector_key},
        )
        assert opt_top.status_code == 200
        assert opt_top.json()["data"]["options"][0]["code"] == "GPS"

        mm = api.get("/makes-models", params={"query": "zoe"}, headers={"X-API-Key": settings.api_key})
        assert mm.status_code == 200
        assert mm.json()["ok"] is True
        assert mm.json()["data"]["makes"][0]["models"][0]["make_model"] == "RENAULT::ZOE"


def test_mcp_auth_and_all_seven_tools(tmp_path):
    settings, _, api = _build_test_api(tmp_path)
    base_headers = {"Accept": "application/json, text/event-stream"}

    def rpc(method: str, **params):
        return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}

    with api:
        # Missing or wrong API key -> 401
        assert api.post("/mcp", headers=base_headers, json=rpc("tools/list")).status_code == 401
        assert (
            api.post("/mcp", headers={**base_headers, "X-API-Key": "wrong"}, json=rpc("tools/list")).status_code
            == 401
        )

        # Accepts API_KEY
        init_api_key = api.post(
            "/mcp",
            headers={**base_headers, "X-API-Key": settings.api_key},
            json=rpc(
                "initialize",
                protocolVersion="2025-11-25",
                capabilities={},
                clientInfo={"name": "test", "version": "1"},
            ),
        )
        assert init_api_key.status_code == 200
        assert "tools" in init_api_key.json()["result"]["capabilities"]

        # Accepts CENTRALE_CONNECTOR_KEY
        mcp_headers = {**base_headers, "X-API-Key": settings.connector_key}
        tools_resp = api.post("/mcp", headers=mcp_headers, json=rpc("tools/list"))
        assert tools_resp.status_code == 200
        tools = tools_resp.json()["result"]["tools"]
        assert {tool["name"] for tool in tools} == {
            "centrale_search",
            "centrale_listing",
            "centrale_listings",
            "centrale_price_stats",
            "centrale_metadata",
            "centrale_options",
            "centrale_makes_models",
        }
        assert all(tool["annotations"]["readOnlyHint"] for tool in tools)

        # 1. centrale_search
        r_search = api.post(
            "/mcp",
            headers=mcp_headers,
            json=rpc("tools/call", name="centrale_search", arguments={"filters": {"make": "RENAULT", "model": "ZOE"}, "limit": 5}),
        ).json()["result"]
        assert not r_search.get("isError"), r_search
        assert len(r_search["structuredContent"]["items"]) == 2

        # 2. centrale_listing
        r_listing = api.post(
            "/mcp",
            headers=mcp_headers,
            json=rpc("tools/call", name="centrale_listing", arguments={"ref": "E119617689"}),
        ).json()["result"]
        assert not r_listing.get("isError"), r_listing
        assert r_listing["structuredContent"]["item"]["id"] == "E119617689"

        # 3. centrale_listings
        r_listings = api.post(
            "/mcp",
            headers=mcp_headers,
            json=rpc("tools/call", name="centrale_listings", arguments={"refs": ["E119617689", "W102941021"]}),
        ).json()["result"]
        assert not r_listings.get("isError"), r_listings
        assert [entry["ref"] for entry in r_listings["structuredContent"]["items"]] == ["E119617689", "W102941021"]

        # 4. centrale_price_stats
        r_stats = api.post(
            "/mcp",
            headers=mcp_headers,
            json=rpc("tools/call", name="centrale_price_stats", arguments={"filters": {"make": "RENAULT", "model": "ZOE"}}),
        ).json()["result"]
        assert not r_stats.get("isError"), r_stats
        assert r_stats["structuredContent"]["median"] == 9500.0

        # 5. centrale_metadata
        r_meta = api.post(
            "/mcp",
            headers=mcp_headers,
            json=rpc("tools/call", name="centrale_metadata", arguments={"make": "RENAULT"}),
        ).json()["result"]
        assert not r_meta.get("isError"), r_meta
        assert "sorts" in r_meta["structuredContent"]

        # 6. centrale_options
        r_opts = api.post(
            "/mcp",
            headers=mcp_headers,
            json=rpc("tools/call", name="centrale_options", arguments={"query": "cam"}),
        ).json()["result"]
        assert not r_opts.get("isError"), r_opts
        assert [o["code"] for o in r_opts["structuredContent"]["options"]] == ["camera", "camden"]

        # 7. centrale_makes_models
        r_mm = api.post(
            "/mcp",
            headers=mcp_headers,
            json=rpc("tools/call", name="centrale_makes_models", arguments={"query": "zoe"}),
        ).json()["result"]
        assert not r_mm.get("isError"), r_mm
        assert r_mm["structuredContent"]["makes"][0]["make"] == "RENAULT"


def test_rate_limit_disabled_by_default_and_enforced_when_configured(tmp_path):
    settings, _, api = _build_test_api(tmp_path, rate_limit=2)
    headers = {"X-API-Key": settings.api_key}
    with api:
        assert api.get("/options", params={"query": "cam"}, headers=headers).status_code == 200
        assert api.get("/options", params={"query": "cam"}, headers=headers).status_code == 200
        assert api.get("/options", params={"query": "cam"}, headers=headers).status_code == 429
