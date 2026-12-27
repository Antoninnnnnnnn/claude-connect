import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.vinted_client import VintedClient, VintedError


def card(item_id=123456, title="Baskets Nike", price="45,00"):
    prefix = f"product-item-id-{item_id}"
    return f"""
    <div data-testid="grid-item">
      <article data-testid="{prefix}">
        <img data-testid="{prefix}--image--img" src="https://images.vinted.net/example.webp">
        <a data-testid="{prefix}--overlay-link" href="/items/{item_id}-baskets-nike?referrer=catalog"
           title="{title}, Marque: Nike, État: Très bon état, Taille: 42, 45.00 €, 48.50 €">Annonce</a>
        <button data-testid="{prefix}--favourite"><span data-testid="favourite-count-text">7</span></button>
        <p data-testid="{prefix}--description-title">Nike</p>
        <p data-testid="{prefix}--description-subtitle">42 · Très bon état</p>
        <p data-testid="{prefix}--price-text">{price} €</p>
        <span data-testid="total-combined-price">48,50 €</span>
      </article>
    </div>
    """


def catalog(*cards, chips=(), more=False):
    filters = "".join(f'<div data-testid="catalog--selected-filter-{chip}"></div>' for chip in chips)
    link = '<a data-testid="catalog-pagination--next-page" href="/catalog?page=2">Suivant</a>' if more else ""
    return f"<html>{filters}{''.join(cards)}{link}</html>"


def page(html):
    return httpx.Response(200, text=html, headers={"content-type": "text/html; charset=utf-8"})


class MockVinted(VintedClient):
    def __init__(self, settings, handler):
        super().__init__(settings)
        self.handler = handler
        self.requests = []

    async def start(self):
        async def upstream(request):
            self.requests.append(request)
            return await self.handler(request)

        self._client = httpx.AsyncClient(transport=httpx.MockTransport(upstream))


def serve(settings, response):
    async def handler(_):
        return response if isinstance(response, httpx.Response) else page(response)

    client = MockVinted(settings, handler)
    return client, TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key})


def test_search_maps_filters_and_reuses_page_for_stats(settings):
    client, api = serve(settings, catalog(
        card(), card(111, "Paire à 50 €", "50,00"), card(222, "Une autre paire", "65,00"),
        card(333, "Baskets en très bon état", "80,00"), card(444, "Hors budget", "150,00"), card(),
        chips=("query-Nike Air", "priceTo-80", "catalogIds-1904", "sizeIds-207", "statusIds-2", "brandIds-53"),
        more=True,
    ))
    filters = dict(query="Nike Air", price_max=80, catalog="1904", size="207", condition="Très bon état", brand="53")
    with api:
        response = api.get("/search", params={**filters, "per_page": 1, "include_photo": True})
        assert response.status_code == 200, response.text
        stats = api.get("/price-stats", params={**filters, "include_comparables": True}).json()["data"]
        narrowed = api.get("/search", params={**filters, "match_terms": "baskets état"}).json()["data"]
    assert len(client.requests) == 1
    request = client.requests[0]
    assert request.url.path == "/catalog"
    assert request.url.params["catalog[]"] == "1904"
    assert request.url.params["status_ids[]"] == "2"
    data = response.json()["data"]
    assert data["items"][0] == dict(id=123456, title="Baskets Nike", brand="Nike", size="42", condition="Très bon état",
                                    price=45, currency="EUR", total_item_price=48.5, favorite_count=7,
                                    url="https://www.vinted.fr/items/123456-baskets-nike",
                                    photo="https://images.vinted.net/example.webp")
    assert data["pagination"]["has_next_page"] is True
    assert data["pagination"]["page_count_observed"] == 4
    assert stats["price_basis"] == "active_asking_prices"
    assert stats["median"] == 57.5
    assert stats["q1"] == 48.75 and stats["q3"] == 68.75
    assert [row["price"] for row in stats["comparables"]] == [45, 50, 65, 80]
    assert [row["id"] for row in narrowed["items"]] == [333]


@pytest.mark.parametrize(("html", "status", "result"), [
    (catalog(), 502, "upstream_format"),
    (catalog(card()), 422, "unconfirmed_filters"),
    (catalog('<section data-testid="search-empty-state"></section>', chips=("query-abcd",)), 200, "empty"),
])
def test_distinguishes_no_results_from_broken_catalog(settings, html, status, result):
    client, api = serve(settings, html)
    with api:
        response = api.get("/search", params={"query": "abcd"})
    assert response.status_code == status
    if status == 200:
        assert response.json()["data"]["items"] == []
    else:
        assert response.json()["code"] == result
    if status == 422:
        assert response.headers["content-type"].startswith("application/json")
        assert client.health_status()["last_error"] is None


@pytest.mark.parametrize("endpoint", ["/search", "/price-stats"])
def test_incompatible_size_is_a_json_parameter_error(settings, endpoint):
    # Vinted keeps the category chip but omits the incompatible size chip.
    html = catalog(card(), chips=("catalogIds-1904",))
    client, api = serve(settings, html)
    with api:
        response = api.get(endpoint, params={"catalog": "1904", "size": "208"})
    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/json")
    assert response.json()["ok"] is False
    assert response.json()["code"] == "unconfirmed_filters"
    assert client.health_status()["last_error"] is None


def test_brand_is_omitted_when_vinted_displays_item_title_instead(settings):
    no_brand = card(title="Sac noir").replace(", Marque: Nike", "").replace(
        'data-testid="product-item-id-123456--description-title">Nike',
        'data-testid="product-item-id-123456--description-title">Sac noir',
    )
    _, api = serve(settings, catalog(no_brand))
    with api:
        row = api.get("/search").json()["data"]["items"][0]
    assert row["title"] == "Sac noir"
    assert "brand" not in row


@pytest.mark.parametrize("label", ["Marque", "Brand", "Marke", "Marca"])
def test_brand_uses_explicit_label_even_when_same_as_item_title(settings, label):
    explicit_brand = card(title="Nike").replace("Marque:", f"{label}:")
    _, api = serve(settings, catalog(explicit_brand))
    with api:
        row = api.get("/search").json()["data"]["items"][0]
    assert row["title"] == "Nike"
    assert row["brand"] == "Nike"


def test_empty_filtered_page_does_not_hide_next_page(settings):
    async def handler(request):
        title = "Sweat Carhartt" if request.url.params["page"] == "1" else "Carhartt Detroit J97"
        return page(catalog(card(title=title), chips=("query-Carhartt",), more=True))

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        params = {"query": "Carhartt", "match_terms": "detroit j97", "per_page": 96}
        first = api.get("/search", params={**params, "page": 1}).json()["data"]
        second = api.get("/search", params={**params, "page": 2}).json()["data"]
    assert first["items"] == [] and first["pagination"]["has_next_page"] is True
    assert first["warnings"]
    assert second["items"][0]["title"] == "Carhartt Detroit J97"
    assert len(client.requests) == 2


def test_condition_union_and_exclusions_share_search_sample_with_stats(settings):
    html = catalog(
        card(title="Carhartt Detroit", price="20,00"),
        card(111, "Carhartt Detroit", "80,00").replace("Très bon état", "Bon état"),
        card(222, "Detroit Style", "1,00"),
        card(333, "Estilo Detroit", "2,00"),
        card(444, "Detroit Lifestyle", "60,00"),
        card(555, "Autre veste", "99,00"),
        chips=("query-detroit", "statusIds-2", "statusIds-3"),
    )
    client, api = serve(settings, html)
    filters = {"query": "detroit", "match_terms": "detroit", "exclude_terms": "style,estilo",
               "condition": "very_good,good", "per_page": 96}
    with api:
        result = api.get("/search", params=filters).json()["data"]
        response = api.get("/price-stats", params=filters)
        assert response.status_code == 200, response.text
        stats = response.json()["data"]
    assert len(client.requests) == 1
    assert client.requests[0].url.params["search_text"] == "detroit"
    assert client.requests[0].url.params.get_list("status_ids[]") == ["2", "3"]
    assert [row["id"] for row in result["items"]] == [123456, 111, 444]
    assert stats["count"] == 3 and stats["median"] == 60
    assert any("mots exclus" in warning for warning in result["warnings"])


def test_condition_aliases_are_deduplicated(settings):
    client, api = serve(settings, catalog(card(), chips=("statusIds-6",)))
    with api:
        response = api.get("/search", params={"condition": "new,new_with_tags,6"})
    assert response.status_code == 200
    assert client.requests[0].url.params.get_list("status_ids[]") == ["6"]


@pytest.mark.parametrize("words", ["airmax", "det"])
def test_match_terms_requires_whole_words(settings, words):
    _, api = serve(settings, catalog(card(title="Nike Air Max Detroit")))
    with api:
        data = api.get("/search", params={"match_terms": words}).json()["data"]
    assert data["items"] == []


def test_price_stats_combines_pages_without_duplicate_prices(settings):
    async def handler(request):
        if request.url.params["page"] == "1":
            return page(catalog(card(price="10,00"), card(111, price="30,00"), more=True))
        return page(catalog(card(111, price="900,00"), card(222, price="50,00")))

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        response = api.get("/price-stats", params={"pages": 3, "include_comparables": True})
    assert response.status_code == 200, response.text
    result = response.json()["data"]
    assert result["count"] == result["sample_size"] == 3
    assert result["median"] == 30 and result["min"] == 10 and result["max"] == 50
    assert result["pages_requested"] == 3 and result["pages_fetched"] == 2
    assert result["observed_until"] >= result["observed_at"]
    assert len(client.requests) == 2
    assert len({row["id"] for row in result["comparables"]}) == 3


def test_price_stats_continues_after_empty_filtered_page(settings):
    async def handler(request):
        if request.url.params["page"] == "1":
            return page(catalog(card(title="Sweat"), more=True))
        return page(catalog(card(title="Detroit")))

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        result = api.get("/price-stats", params={"pages": 2, "match_terms": "detroit"}).json()["data"]
    assert result["count"] == 1 and result["pages_fetched"] == 2
    assert any(message.startswith("Page 1 :") for message in result["warnings"])


def test_price_stats_does_not_return_partial_success_on_page_error(settings):
    async def handler(request):
        return page(catalog(card(), more=True) if request.url.params["page"] == "1" else "<html></html>")

    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        response = api.get("/price-stats", params={"pages": 2})
    assert response.status_code == 502
    assert response.json()["ok"] is False and "data" not in response.json()


def test_price_stats_deadline_covers_all_pages(settings):
    async def handler(request):
        # Each page fits in the deadline; their cumulative time does not.
        await asyncio.sleep(0.12)
        return page(catalog(card(), more=True))

    settings.vinted_deadline = 0.2
    client = MockVinted(settings, handler)
    with TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key}) as api:
        response = api.get("/price-stats", params={"pages": 3})
    assert response.status_code == 504
    assert response.json()["code"] == "upstream_timeout" and "data" not in response.json()
    assert len(client.requests) == 2


@pytest.mark.parametrize("pages", [0, 4])
def test_price_stats_page_limit_is_validated_without_upstream(settings, pages):
    client, api = serve(settings, catalog(card()))
    with api:
        assert api.get("/price-stats", params={"pages": pages}).status_code == 422
    assert not client.requests


@pytest.mark.parametrize(("endpoint", "params"), [
    ("/item", {"url": "https://www.vinted.fr/items/123456", "raw": True}),
    ("/item", {"url": "https://www.vinted.fr/items/123456", "color": "black"}),
    ("/item/123456", {"color": "black"}),
])
def test_item_rejects_unknown_options_without_upstream(settings, endpoint, params):
    client, api = serve(settings, catalog(card()))
    with api:
        response = api.get(endpoint, params=params)
    assert response.status_code == 422 and response.json()["code"] == "invalid_parameter"
    assert not client.requests


def test_item_omits_empty_brand_but_preserves_brand_id_and_raw(settings, item_page_html):
    html = item_page_html.replace('"name": "Nike"', '"name": ""').replace('/brand/53-nike', '/brand/1-unknown')
    _, api = serve(settings, html)
    with api:
        response = api.get("/item/123456", params={"raw": True})
    assert response.status_code == 200
    data = response.json()["data"]
    assert "brand" not in data["item"] and data["item"]["brand_id"] == 1
    assert data["raw"]["brand"] == ""


@pytest.mark.parametrize("params", [{"size": "42,M"}, {"catalog": "outerwear"}, {"condition": "random"},
                                   {"condition": "very_good,unknown"}, {"condition": "good,"}, {"color": "black"},
                                   {"price_min": 60, "price_max": 9}, {"order": "guess"}])
def test_rejects_bad_filters_without_calling_vinted(settings, params):
    client, api = serve(settings, catalog())
    with api:
        assert api.get("/search", params=params).status_code == 422
    assert not client.requests


def test_item_link_opens_correct_market_and_rejects_incomplete_page(settings, item_page_html):
    client, api = serve(settings, item_page_html.replace(
        "</body>", '<button aria-label="Ajouté aux favoris par 7 utilisateurs" data-testid="favourite-button">7</button></body>'
    ).replace("www.vinted.fr", "www.vinted.de"))
    with api:
        r = api.get("/item", params={"url": "https://www.vinted.de/items/123456-test?tracking=removed", "include_seller": True})
    assert r.status_code == 200
    assert client.requests[0].url.host == "www.vinted.de"
    assert not client.requests[0].url.query
    assert r.json()["data"]["item"]["favorite_count"] == 7
    assert r.json()["data"]["item"]["seller"]["profile_url"].startswith("https://www.vinted.de/")

    _, api = serve(settings, '<html><meta property="og:title" content="Vinted"></html>')
    with api:
        assert api.get("/item/123456").json()["code"] == "upstream_format"


def test_missing_item_and_rate_limit_are_distinct(settings):
    client, api = serve(settings, httpx.Response(404))
    with api:
        r = api.get("/item/123456")
        assert r.status_code == 404 and r.json()["code"] == "item_not_found"
    assert len(client.requests) == 1

    client, api = serve(settings, httpx.Response(429, headers={"Retry-After": "15"}))
    with api:
        r = api.get("/search")
        assert r.status_code == 503 and r.headers["retry-after"] == "15"
        assert api.get("/search", params={"query": "different"}).json()["code"] == "rate_limited"
    assert len(client.requests) == 1


def test_joins_parallel_queries_and_recovers_after_a_timeout(settings):
    async def scenario():
        async def handler(request):
            query = request.url.params["search_text"]
            if query == "slow":
                await asyncio.sleep(5)
            else:
                await asyncio.sleep(0.01)
            return page(catalog(card(), chips=(f"query-{query}",)))

        settings.vinted_deadline = 0.15
        client = MockVinted(settings, handler)
        await client.start()
        try:
            one, two = await asyncio.gather(client.search(query="Nike"), client.search(query="Nike", per_page=1))
            assert one == {**two, "pagination": {**two["pagination"], "per_page": 20}}
            assert len(client.requests) == 1
            with pytest.raises(VintedError) as caught:
                await client.search(query="slow")
            assert caught.value.code == "upstream_timeout"
            assert client.health_status()["last_error"] == "upstream_timeout"
            await client.search(query="Adidas")
            assert client.health_status()["last_error"] is None
        finally:
            await client.close()

    asyncio.run(scenario())


def test_openapi_and_mcp_use_dedicated_credential(settings):
    _, api = serve(settings, catalog(card(), chips=("query-Nike",)))
    headers = {"Accept": "application/json, text/event-stream"}
    with api:
        schema = api.get("/openapi.json").json()
        assert schema["servers"] == [{"url": "https://vinted.example/vinted-api"}]
        assert schema["paths"]["/search"]["get"]["security"] == [{"VintedKey": []}]
        assert schema["components"]["securitySchemes"]["VintedKey"]["name"] == "X-API-Key"
        assert api.get("/search", headers={"X-API-Key": "wrong"}).status_code == 401
        assert api.get("/search", params={"query": "Nike"}, headers={"X-API-Key": settings.connector_key}).status_code == 200

        def rpc(method, **params):
            return dict(jsonrpc="2.0", id=1, method=method, params=params)

        assert api.post("/mcp", headers=headers, json=rpc("tools/list")).status_code == 401
        headers["X-API-Key"] = settings.connector_key
        init = api.post("/mcp", headers=headers, json=rpc(
            "initialize", protocolVersion="2025-11-25", capabilities={}, clientInfo={"name": "test", "version": "1"}
        ))
        assert init.status_code == 200 and "tools" in init.json()["result"]["capabilities"]
        tools = api.post("/mcp", headers=headers, json=rpc("tools/list")).json()["result"]["tools"]
        assert {tool["name"] for tool in tools} == {"vinted_item", "vinted_items", "vinted_search", "vinted_price_stats", "vinted_brands", "vinted_catalogs", "vinted_sizes"}
        assert all(tool["annotations"]["readOnlyHint"] for tool in tools)
        result = api.post("/mcp", headers=headers, json=rpc(
            "tools/call", name="vinted_search", arguments={"filters": {"query": "Nike"}}
        )).json()["result"]
        assert not result.get("isError"), result
        assert result["structuredContent"]["items"][0]["id"] == 123456
        assert "description" not in result["structuredContent"]["items"][0]


# ---------------------------------------------------------------- bandwidth rules


def test_price_filter_is_local_and_never_sent_to_vinted(settings):
    client, api = serve(settings, catalog(card(111, "A 50 €", "50,00"), card(222, "A 150 €", "150,00"), chips=("query-x",)))
    with api:
        cheap = api.get("/search", params={"query": "x", "price_max": 80}).json()["data"]
        dear = api.get("/search", params={"query": "x", "price_min": 100}).json()["data"]
    assert len(client.requests) == 1, "same upstream URL whatever the budget: second call served from cache"
    params = client.requests[0].url.params
    assert "price_from" not in params and "price_to" not in params
    assert [r["id"] for r in cheap["items"]] == [111]
    assert [r["id"] for r in dear["items"]] == [222]


def test_fresh_bypasses_local_cache_with_a_neutral_variant(settings):
    client, api = serve(settings, catalog(card(), chips=("query-x",)))
    with api:
        api.get("/search", params={"query": "x"})
        api.get("/search", params={"query": "x"})
        api.get("/search", params={"query": "x", "fresh": True})
    assert len(client.requests) == 2
    assert "price_from" not in client.requests[0].url.params
    assert client.requests[1].url.params.get("price_from") == "0"


def test_gone_item_is_never_requested_again(settings):
    client, api = serve(settings, httpx.Response(404, text="gone"))
    with api:
        first = api.get("/item/987")
        second = api.get("/item/987")
    assert first.status_code == 404 and second.status_code == 404
    assert len(client.requests) == 1


def test_requests_ask_for_br_then_gzip(settings):
    import asyncio
    from app.vinted_client import VintedClient

    async def check():
        c = VintedClient(settings)
        await c.start()
        try:
            assert c._client.headers["accept-encoding"] == "br, gzip"
        finally:
            await c.close()

    asyncio.run(check())


def test_403_on_proxy_rests_the_line_and_retries_once_on_another(settings, monkeypatch):
    import asyncio
    from app.vinted_client import VintedClient

    settings.vinted_proxy = "http://line1,http://line2"
    settings.vinted_proxy_always = True
    settings.vinted_proxy_line_gap = 0
    seen = []

    async def run():
        c = VintedClient(settings)
        await c.start()

        def make(proxy=None):
            async def handler(request):
                seen.append(proxy)
                return httpx.Response(403) if len(seen) == 1 else page(catalog(card(), chips=("query-x",)))
            return httpx.AsyncClient(transport=httpx.MockTransport(handler))

        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        c._make_client = make
        try:
            result = await c.search(query="x")
        finally:
            await c.close()
        return c, result

    c, result = asyncio.run(run())
    assert len(seen) == 2 and seen[0] != seen[1], "retry goes to another IP"
    assert result["items"]
    assert c.health_status()["proxy_pool"]["resting"] == 1
    assert c.health_status()["traffic"]["line_switches"] == 1


async def _no_sleep(*_args, **_kwargs):
    return None


# ---------------------------------------------------------------- concurrency with the proxy pool


def _pool_client(settings, monkeypatch, handler_for_line):
    import asyncio as _asyncio
    from app.vinted_client import VintedClient

    settings.vinted_proxy = ",".join(f"http://line{i}" for i in range(1, 9))
    settings.vinted_proxy_always = True
    settings.vinted_proxy_line_gap = 0
    c = VintedClient(settings)

    def make(proxy=None):
        async def handler(request):
            return await handler_for_line(proxy, request)
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    c._make_client = make
    return c


def test_parallel_items_on_the_pool_are_not_serialized_by_the_global_throttle(settings, monkeypatch, item_page_html):
    import asyncio
    import time

    settings.vinted_min_interval = 2.0  # would take >10 s for 6 items if the global throttle applied

    async def handler(proxy, request):
        await asyncio.sleep(0.05)
        item_id = request.url.path.split("/")[2].split("-")[0]
        return page(item_page_html.replace("123456", item_id))

    async def run():
        c = _pool_client(settings, monkeypatch, handler)
        await c.start()
        try:
            start = time.monotonic()
            results = await asyncio.gather(*(c.item(1234560 + i) for i in range(6)), return_exceptions=True)
            return time.monotonic() - start, results
        finally:
            await c.close()

    elapsed, results = asyncio.run(run())
    assert elapsed < 1.5, elapsed
    assert all(not isinstance(r, Exception) for r in results), results


def test_ssl_error_on_a_line_rests_it_and_retries_on_another(settings, monkeypatch):
    import asyncio
    import ssl as ssl_module

    calls = []

    async def handler(proxy, request):
        calls.append(proxy)
        if len(calls) == 1:
            raise ssl_module.SSLError("[SSL: WRONG_VERSION_NUMBER] wrong version number")
        return page(catalog(card(), chips=("query-x",)))

    async def run():
        c = _pool_client(settings, monkeypatch, handler)
        await c.start()
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        try:
            return c, await c.search(query="x")
        finally:
            await c.close()

    c, result = asyncio.run(run())
    assert result["items"] and len(calls) == 2 and calls[0] != calls[1]
    assert c.health_status()["proxy_pool"]["resting"] == 1


def test_item_uses_slug_path_seen_in_search_and_skips_the_redirect(settings, item_page_html):
    paths = []

    async def handler(request):
        paths.append(request.url.path)
        if request.url.path == "/catalog":
            return page(catalog(card(), chips=("query-x",)))
        return page(item_page_html)

    client = MockVinted(settings, handler)
    _, api = client, TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key})
    with api:
        api.get("/search", params={"query": "x"})
        api.get("/item/123456")
    assert paths == ["/catalog", "/items/123456-baskets-nike"]


def test_busy_cap_is_configurable(settings):
    from app.config import Settings

    assert Settings(_env_file=None, API_KEY="k").vinted_max_pending == 64


# ---------------------------------------------------------------- catalog cap and price_server


def test_page_beyond_the_vinted_cap_is_a_clear_422_without_upstream_call(settings):
    client, api = serve(settings, catalog(card(), chips=("query-x",)))
    with api:
        response = api.get("/search", params={"query": "x", "page": 11})
    body = response.json()
    assert response.status_code == 422 and body["code"] == "page_limit"
    assert "10 pages" in body["error"] and "price_server" in body["error"]
    assert not client.requests


def test_last_catalog_page_reports_the_cap_instead_of_a_next_page(settings):
    client, api = serve(settings, catalog(card(), chips=("query-x",), more=True))
    with api:
        data = api.get("/search", params={"query": "x", "page": 10}).json()["data"]
    assert data["pagination"]["has_next_page"] is False
    assert any("Plafond Vinted" in w for w in data["warnings"])


def test_price_server_sends_the_budget_upstream_only_when_asked(settings):
    client, api = serve(settings, catalog(card(), chips=("query-x", "priceFrom-15", "priceTo-60")))
    with api:
        api.get("/search", params={"query": "x", "price_min": 15, "price_max": 60, "price_server": True})
    params = client.requests[0].url.params
    assert params["price_from"] == "15" and params["price_to"] == "60"


def test_h2_semaphore_error_is_a_retryable_connection_error_not_a_500(settings, monkeypatch):
    import asyncio

    calls = []

    async def handler(proxy, request):
        calls.append(proxy)
        if len(calls) == 1:
            raise ValueError("semaphore released too many times")
        return page(catalog(card(), chips=("query-x",)))

    async def run():
        c = _pool_client(settings, monkeypatch, handler)
        await c.start()
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        try:
            return c, await c.search(query="x")
        finally:
            await c.close()

    c, result = asyncio.run(run())
    assert result["items"] and len(calls) == 2 and calls[0] != calls[1]
    assert c.health_status()["proxy_pool"]["resting"] == 1


def test_timeouts_are_logged_and_rest_the_line(settings, monkeypatch, tmp_path):
    import asyncio
    import json as _json

    monkeypatch.setenv("TRAFFIC_LOG_DIR", str(tmp_path))
    calls = []

    async def handler(proxy, request):
        calls.append(proxy)
        if len(calls) == 1:
            raise httpx.ReadTimeout("slow line")
        return page(catalog(card(), chips=("query-x",)))

    async def run():
        c = _pool_client(settings, monkeypatch, handler)
        await c.start()
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        try:
            return await c.search(query="x")
        finally:
            await c.close()

    assert asyncio.run(run())["items"]
    rows = [_json.loads(line) for f in tmp_path.glob("traffic-*.jsonl") for line in f.read_text().splitlines()]
    assert any(r["status"] == "timeout" and r["svc"] == "vinted" for r in rows)


def test_page_downloads_are_capped_so_a_burst_queues_instead_of_slowing_everyone(settings, monkeypatch):
    import asyncio

    settings.vinted_max_concurrency = 3
    active = {"now": 0, "max": 0}

    async def handler(proxy, request):
        active["now"] += 1
        active["max"] = max(active["max"], active["now"])
        await asyncio.sleep(0.05)
        active["now"] -= 1
        return page(catalog(card(), chips=(f"query-{request.url.params['search_text']}",)))

    async def run():
        c = _pool_client(settings, monkeypatch, handler)
        settings.vinted_proxy_line_gap = 0
        await c.start()
        try:
            return await asyncio.gather(*(c.search(query=f"q{i}") for i in range(12)))
        finally:
            await c.close()

    results = asyncio.run(run())
    assert len(results) == 12 and all(r["items"] for r in results)
    assert active["max"] <= 3, active
