"""Tests for proxy DNS cache, slow-exit hedging, batch /items, fields= projection, and multi-domain /price-stats."""

import asyncio
import socket
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.vinted_client import VintedClient, VintedError
from test_connector import MockVinted, card, catalog, page


# ----------------------------------------------------------------- DNS cache


def test_proxy_dns_cache_caches_ipv4_and_refreshes_after_ttl(settings, monkeypatch):
    async def run():
        settings.proxy_dns_ttl = 60.0
        c = VintedClient(settings)
        calls = []
        loop = asyncio.get_running_loop()

        async def fake_getaddrinfo(host, port, *, family=0, type=0):
            calls.append((host, port, family))
            ip = "203.0.113.10" if len(calls) == 1 else "203.0.113.20"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)

        line = "http://user-session-6k7yab-time-30:pw@proxy.example.net:8080"
        first = await c._resolved(line)
        second = await c._resolved(line)
        assert first == "http://user-session-6k7yab-time-30:pw@203.0.113.10:8080"
        assert second == first
        assert len(calls) == 1, "second call served from DNS cache"

        # Expire TTL -> re-resolves.
        c._dns["proxy.example.net"] = (time.monotonic() - 1.0, "203.0.113.10")
        third = await c._resolved(line)
        assert third == "http://user-session-6k7yab-time-30:pw@203.0.113.20:8080"
        assert len(calls) == 2

    asyncio.run(run())


def test_proxy_dns_cache_skips_ip_literals_and_zero_ttl_and_uses_stale_on_failure(settings, monkeypatch):
    async def run():
        c = VintedClient(settings)
        loop = asyncio.get_running_loop()
        calls = 0

        async def failing_getaddrinfo(host, port, *, family=0, type=0):
            nonlocal calls
            calls += 1
            raise socket.gaierror("dns down")

        monkeypatch.setattr(loop, "getaddrinfo", failing_getaddrinfo)

        # Literal IPv4: no DNS lookup.
        ip_line = "http://u:p@198.51.100.5:3128"
        assert await c._resolved(ip_line) == ip_line
        assert calls == 0

        # Stale cached IP beats a failing resolver.
        c._dns["proxy.example.net"] = (time.monotonic() - 10.0, "198.51.100.99")
        assert await c._resolved("http://u:p@proxy.example.net:3128") == "http://u:p@198.51.100.99:3128"
        assert calls == 1

        # Uncached failing resolver returns original URL.
        assert await c._resolved("http://u:p@unknown.example.net:3128") == "http://u:p@unknown.example.net:3128"
        assert calls == 2

        # TTL = 0 disables caching completely.
        settings.proxy_dns_ttl = 0.0
        assert await c._resolved("http://u:p@proxy.example.net:3128") == "http://u:p@proxy.example.net:3128"
        assert calls == 2

    asyncio.run(run())


# ------------------------------------------------------------ slow-exit hedging


def test_slow_proxy_get_hedges_onto_different_line_and_cancels_loser(settings):
    async def run():
        settings.vinted_proxy = "http://u-session-111111-time-30:p@198.51.100.1:80,http://u-session-222222-time-30:p@198.51.100.2:80"
        settings.vinted_proxy_always = True
        settings.vinted_proxy_line_gap = 0
        settings.hedge_after = 0.05

        c = VintedClient(settings)
        seen_proxies = []
        cancelled_first = {"flag": False}

        def make(proxy=None):
            async def handler(request):
                seen_proxies.append(proxy)
                if len(seen_proxies) == 1:
                    try:
                        await asyncio.sleep(5.0)
                    except asyncio.CancelledError:
                        cancelled_first["flag"] = True
                        raise
                return page(catalog(card(777, "Fast hedge", "25,00"), chips=("query-hedge",)))

            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        c._make_client = make
        await c.start()
        try:
            t0 = time.monotonic()
            result = await c.search(query="hedge")
            elapsed = time.monotonic() - t0
            await asyncio.sleep(0.02)
        finally:
            await c.close()

        assert elapsed < 1.0
        assert len(seen_proxies) == 2 and seen_proxies[0] != seen_proxies[1]
        assert result["items"][0]["id"] == 777
        assert c.health_status()["traffic"]["hedged"] == 1
        assert cancelled_first["flag"] is True

    asyncio.run(run())


def test_fast_proxy_get_does_not_hedge(settings):
    async def run():
        settings.vinted_proxy = "http://u:p@198.51.100.1:80,http://u:p@198.51.100.2:80"
        settings.vinted_proxy_always = True
        settings.vinted_proxy_line_gap = 0
        settings.hedge_after = 0.5

        c = VintedClient(settings)
        calls = 0

        def make(proxy=None):
            async def handler(request):
                nonlocal calls
                calls += 1
                return page(catalog(card(), chips=("query-fast",)))

            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        c._make_client = make
        await c.start()
        try:
            await c.search(query="fast")
        finally:
            await c.close()

        assert calls == 1
        assert "hedged" not in c.health_status()["traffic"]

    asyncio.run(run())


def test_hedging_skipped_when_saturated_or_disabled(settings):
    async def run():
        settings.vinted_proxy = "http://u:p@198.51.100.1:80,http://u:p@198.51.100.2:80"
        settings.vinted_proxy_always = True
        settings.vinted_proxy_line_gap = 0
        settings.vinted_max_concurrency = 1  # saturated as soon as 1 request is in flight
        settings.hedge_after = 0.03

        c = VintedClient(settings)
        calls = 0

        def make(proxy=None):
            async def handler(request):
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.08)
                return page(catalog(card(), chips=("query-sat",)))

            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        c._make_client = make
        await c.start()
        try:
            await c.search(query="sat")
        finally:
            await c.close()

        assert calls == 1
        assert "hedged" not in c.health_status()["traffic"]

    asyncio.run(run())


def test_settings_defaults_for_dns_ttl_and_hedge_after():
    s = Settings(_env_file=None, API_KEY="k")
    assert s.proxy_dns_ttl == 900.0
    assert s.hedge_after == 3.5


# ----------------------------------------------------------- batch GET /items


def _item_html_for(item_page_html: str, item_id: int, title: str, price: float, host: str = "www.vinted.fr") -> str:
    return (
        item_page_html
        .replace("123456", str(item_id))
        .replace("Nike Air Max 90", title)
        .replace("45.0", str(price))
        .replace("45,00", f"{price:.2f}".replace(".", ","))
        .replace("www.vinted.fr", host)
    )


def test_batch_items_endpoint_preserves_order_handles_urls_and_partial_errors(settings, item_page_html):
    async def handler(request):
        path = request.url.path
        if "/items/300" in path:
            return httpx.Response(404, text="not found")
        if "/items/100" in path:
            await asyncio.sleep(0.03)
            return page(_item_html_for(item_page_html, 100, "Item Cent", 10.0))
        if "/items/200" in path:
            return page(_item_html_for(item_page_html, 200, "Item DeuxCents", 20.0, host="www.vinted.de"))
        raise AssertionError(f"Unexpected path {path}")

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        resp = api.get(
            "/items",
            params={
                "ids": "100,300,https://www.vinted.de/items/200-test-slug,100",
                "include_seller": True,
                "fields": "title,price,url",
            },
        )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["count"] == 2
    assert [item["id"] for item in data["items"]] == [100, 200]
    assert set(data["items"][0].keys()) == {"id", "title", "price", "url"}
    assert data["items"][0]["title"] == "Item Cent"
    assert data["items"][1]["title"] == "Item DeuxCents"
    assert "300" in data["errors"]
    assert data["errors"]["300"]["code"] == "item_not_found"


def test_batch_items_bounds_concurrency_to_four(settings, item_page_html):
    active = {"now": 0, "max": 0}

    async def handler(request):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.04)
        active["now"] -= 1
        item_id = int(request.url.path.split("/items/")[1].split("-")[0])
        return page(_item_html_for(item_page_html, item_id, f"Item {item_id}", float(item_id)))

    async def run():
        client = MockVinted(settings, handler)
        await client.start()
        try:
            ids = [1000 + i for i in range(10)]
            data = await client.batch_items(ids)
            assert [it["id"] for it in data["items"]] == ids
            assert data["errors"] == {}
            assert active["max"] <= 4
        finally:
            await client.close()

    asyncio.run(run())


@pytest.mark.parametrize("bad_ids", [
    ",".join(str(i) for i in range(1, 22)),  # 21 items > max 20
    "not-an-id",
    "123,https://evil.example/items/456",
    " , ",
])
def test_batch_items_rejects_invalid_or_excessive_ids_without_upstream(settings, bad_ids):
    async def handler(_):
        return page("")

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        resp = api.get("/items", params={"ids": bad_ids})
    assert resp.status_code == 422
    assert not client.requests


def test_mcp_vinted_items_tool(settings, item_page_html):
    async def handler(request):
        item_id = int(request.url.path.split("/items/")[1].split("-")[0])
        return page(_item_html_for(item_page_html, item_id, f"MCP {item_id}", 15.0))

    client = MockVinted(settings, handler)
    headers = {"Accept": "application/json, text/event-stream", "X-API-Key": settings.connector_key}
    with TestClient(create_app(settings, client)) as api:
        resp = api.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "vinted_items",
                    "arguments": {"ids": [101, 102], "fields": "title,price"},
                },
            },
        ).json()["result"]
    assert not resp.get("isError"), resp
    sc = resp["structuredContent"]
    assert [i["id"] for i in sc["items"]] == [101, 102]
    assert set(sc["items"][0].keys()) == {"id", "title", "price"}
    assert sc["errors"] == {}


# --------------------------------------------------------- fields= projection


def test_search_fields_projection_keeps_id_and_does_not_corrupt_cache(settings):
    async def handler(_):
        return page(catalog(card(123, "Nike Dunk", "55,00"), chips=("query-dunk",)))

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        projected = api.get("/search", params={"query": "dunk", "fields": "title, price"}).json()["data"]
        full = api.get("/search", params={"query": "dunk"}).json()["data"]
    assert len(client.requests) == 1, "both requests served from same search cache"
    assert projected["items"] == [{"id": 123, "title": "Nike Dunk", "price": 55.0}]
    assert full["items"][0]["brand"] == "Nike"
    assert full["items"][0]["url"].endswith("/items/123-baskets-nike")


def test_search_fields_projection_works_with_include_delivery(settings, item_page_html):
    async def handler(request):
        if request.url.path == "/catalog":
            return page(catalog(card(123456, "Nike Air Max 90", "45,00"), chips=("query-air",)))
        return page(item_page_html)

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        data = api.get(
            "/search",
            params={"query": "air", "include_delivery": True, "fields": "title,final_price"},
        ).json()["data"]
    assert data["items"] == [{"id": 123456, "title": "Nike Air Max 90", "final_price": 52.0}]


def test_mcp_search_fields_projection(settings):
    async def handler(_):
        return page(catalog(card(555, "Veste", "30,00"), chips=("query-veste",)))

    client = MockVinted(settings, handler)
    headers = {"Accept": "application/json, text/event-stream", "X-API-Key": settings.connector_key}
    with TestClient(create_app(settings, client)) as api:
        resp = api.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "vinted_search",
                    "arguments": {"filters": {"query": "veste"}, "fields": "price"},
                },
            },
        ).json()["result"]
    assert not resp.get("isError"), resp
    assert resp["structuredContent"]["items"] == [{"id": 555, "price": 30.0}]


# ---------------------------------------------- multi-domain /price-stats


def test_price_stats_without_domains_omits_by_domain(settings):
    async def handler(_):
        return page(catalog(card(1, "A", "20,00"), card(2, "B", "40,00"), chips=("query-x",)))

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        data = api.get("/price-stats", params={"query": "x"}).json()["data"]
    assert "by_domain" not in data
    assert data["count"] == 2 and data["median"] == 30.0


def test_price_stats_multi_domain_fetches_in_parallel_and_aggregates(settings):
    by_host = {
        "www.vinted.fr": catalog(
            card(1, "FR1", "20,00"), card(2, "FR2", "30,00"), card(3, "FR3", "40,00"), card(4, "FR4", "50,00"),
            chips=("query-jacket",),
        ),
        "www.vinted.de": catalog(
            card(10, "DE1", "60,00"), card(11, "DE2", "80,00"), card(12, "DE3", "100,00"), card(13, "DE4", "120,00"),
            chips=("query-jacket",),
        ),
        "www.vinted.it": catalog(
            card(1, "Shared FR1", "20,00"), card(20, "IT2", "70,00"),
            chips=("query-jacket",),
        ),
    }

    async def handler(request):
        await asyncio.sleep(0.05)
        return page(by_host[request.url.host])

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        t0 = time.monotonic()
        resp = api.get("/price-stats", params={"query": "jacket", "domains": "fr,de,it"})
        elapsed = time.monotonic() - t0
    assert resp.status_code == 200, resp.text
    assert elapsed < 0.5, f"expected parallel fetch, took {elapsed:.2f}s"
    data = resp.json()["data"]
    assert set(data["by_domain"].keys()) == {"fr", "de", "it"}

    assert data["by_domain"]["fr"] == {
        "count": 4, "min": 20.0, "p25": 27.5, "median": 35.0, "p75": 42.5, "max": 50.0, "currency": "EUR",
    }
    assert data["by_domain"]["de"] == {
        "count": 4, "min": 60.0, "p25": 75.0, "median": 90.0, "p75": 105.0, "max": 120.0, "currency": "EUR",
    }
    assert data["by_domain"]["it"] == {
        "count": 2, "min": 20.0, "median": 45.0, "max": 70.0, "currency": "EUR",
    }
    # Shared item id=1 is deduplicated in aggregate stats: 4 (fr) + 4 (de) + 1 unique (it) = 9.
    assert data["count"] == 9
    assert data["min"] == 20.0 and data["max"] == 120.0
    assert data["median"] == 60.0
    assert any("doublon" in w for w in data["warnings"])


def test_price_stats_multi_domain_partial_failure_still_returns_healthy_domains(settings):
    async def handler(request):
        if request.url.host == "www.vinted.de":
            return httpx.Response(503, text="down")
        return page(catalog(card(1, "FR1", "30,00"), chips=("query-x",)))

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        resp = api.get("/price-stats", params={"query": "x", "domains": "fr,de"})
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["by_domain"]["fr"]["count"] == 1
    assert data["by_domain"]["de"]["count"] == 0
    assert "error" in data["by_domain"]["de"]
    assert data["count"] == 1


@pytest.mark.parametrize("bad_domains", [
    "fr,de,it,es,fr,de",  # 6 > max 5
    "fr,us",              # unsupported domain
    " , ",                # empty
])
def test_price_stats_multi_domain_rejects_invalid_domains_without_upstream(settings, bad_domains):
    async def handler(_):
        return page("")

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        resp = api.get("/price-stats", params={"query": "x", "domains": bad_domains})
    assert resp.status_code == 422
    assert resp.json()["code"] == "invalid_domain"
    assert not client.requests


def test_mcp_price_stats_multi_domain(settings):
    by_host = {
        "www.vinted.fr": catalog(card(1, "FR", "40,00"), chips=("query-cap",)),
        "www.vinted.es": catalog(card(2, "ES", "20,00"), chips=("query-cap",)),
    }

    async def handler(req):
        return page(by_host[req.url.host])

    client = MockVinted(settings, handler)
    headers = {"Accept": "application/json, text/event-stream", "X-API-Key": settings.connector_key}
    with TestClient(create_app(settings, client)) as api:
        resp = api.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "vinted_price_stats",
                    "arguments": {"filters": {"query": "cap"}, "domains": "fr,es"},
                },
            },
        ).json()["result"]
    assert not resp.get("isError"), resp
    sc = resp["structuredContent"]
    assert set(sc["by_domain"].keys()) == {"fr", "es"}
    assert sc["by_domain"]["fr"]["median"] == 40.0
    assert sc["by_domain"]["es"]["median"] == 20.0
    assert sc["median"] == 30.0
