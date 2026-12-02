import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.reference import ancestry, parse_brands, parse_catalogs
from test_connector import MockVinted, card, catalog, page


CATALOGS = [
    {"id": 5, "title": "Hommes", "parentId": -1},
    {"id": 2050, "title": "Vêtements", "parentId": 5},
    {"id": 1206, "title": "Manteaux et vestes", "parentId": 2050},
    {"id": 1231, "title": "Chaussures", "parentId": 5},
    {"id": 1242, "title": "Baskets", "parentId": 1231},
    {"id": 1904, "title": "Femmes", "parentId": -1},
    {"id": 4, "title": "Vêtements", "parentId": 1904},
    {"id": 16, "title": "Chaussures", "parentId": 1904},
]


def taxonomy(rows=CATALOGS):
    state = json.dumps({"initialCatalogState": {"data": {"catalogs": rows}}})
    # Next.js may split its JSON state across multiple public hydration frames.
    mid = len(state) // 2
    return "<html>" + "".join(
        f"<script>self.__next_f.push({json.dumps([1, part])})</script>"
        for part in (state[:mid], state[mid:])
    ) + "</html>"


BRANDS = '''<html>
  <a href="/brand/5977-nike-air">Nike Air</a>
  <a href="/brand/53-nike">Nike</a>
  <a href="/brand/53-nike">Nike</a>
  <a href="/brand/88-ralph-lauren">Ralph Lauren</a>
  <a href="https://other.example/brand/999-nike">Nike invalid</a>
  <a href="/brand/123-empty"></a>
</html>'''


def api_for(settings, handler):
    client = MockVinted(settings, handler)
    return client, TestClient(create_app(settings, client), headers={"X-API-Key": settings.api_key})


def test_reference_parsers_scope_ids_and_preserve_category_hierarchy():
    brands = parse_brands(BRANDS.encode(), "https://www.vinted.fr")
    assert {row["id"] for row in brands} == {53, 5977, 88}
    catalogs = parse_catalogs(taxonomy().encode())
    assert [row["id"] for row in ancestry(catalogs, 1206)] == [5, 2050, 1206]
    assert ancestry({1: {"id": 1, "parent_id": 1, "name": "Cycle"}}, 1) == []


@pytest.mark.parametrize("html", [b"<html></html>", b'<script>self.__next_f.push(not_json)</script>',
                                b'<script>self.__next_f.push([1,"missing-state"])</script>'])
def test_missing_hydration_is_not_treated_as_an_empty_taxonomy(html):
    assert parse_catalogs(html) == {}


def test_brand_prefix_lookup_reuses_one_letter_and_distinguishes_variants(settings):
    async def handler(request):
        assert request.url.path == "/brands/by_letter/N"
        return page(BRANDS)

    client, api = api_for(settings, handler)
    with api:
        first = api.get("/brands", params={"query": "Nike", "limit": 1})
        assert first.status_code == 200, first.text
        assert first.json()["data"]["brands"][0]["id"] == 53
        assert first.json()["data"]["has_more"] is True
        second = api.get("/brands", params={"query": "NIKE AIR"}).json()["data"]
        assert [row["id"] for row in second["brands"]] == [5977]
        assert second["observed_at"] == first.json()["data"]["observed_at"]
        assert api.get("/brands", params={"query": "nike unknown"}).json()["data"]["brands"] == []
    assert len(client.requests) == 1


def test_category_search_and_size_lookup_share_the_public_tree(settings):
    async def handler(_):
        return page(taxonomy())

    client, api = api_for(settings, handler)
    with api:
        result = api.get("/catalogs", params={"query": "vestes", "parent_id": 5}).json()["data"]
        assert [row["id"] for row in result["catalogs"]] == [1206]
        assert result["catalogs"][0]["path"] == ["Hommes", "Vêtements", "Manteaux et vestes"]
        root = api.get("/catalogs").json()["data"]
        assert {row["id"] for row in root["catalogs"]} == {5, 1904}
        size = api.get("/sizes", params={"catalog": 1242, "query": "42,5"}).json()["data"]
        assert size["sizes"] == [{"id": 785, "label": "42,5"}]
        assert size["coverage"] == "common_sizes"
        assert api.get("/sizes", params={"catalog": 4, "query": "M"}).json()["data"]["sizes"][0]["id"] == 4
        assert api.get("/sizes", params={"catalog": 1206, "query": "M"}).json()["data"]["sizes"][0]["id"] == 208
        assert api.get("/sizes", params={"catalog": 1206, "query": "unknown"}).json()["data"]["sizes"] == []
    assert len(client.requests) == 1


def test_size_label_is_resolved_and_reuses_explicit_id_search_cache(settings):
    async def handler(request):
        if not request.url.params:
            return page(taxonomy())
        assert request.url.params["size_ids[]"] == "208"
        return page(catalog(card(), chips=("catalogIds-1206", "sizeIds-208")))

    client, api = api_for(settings, handler)
    with api:
        found = api.get("/search", params={"catalog": "1206", "size_label": "M"})
        assert found.status_code == 200, found.text
        assert found.json()["data"]["resolved_filters"] == {"size": "208"}
        explicit = api.get("/search", params={"catalog": "1206", "size": "208"})
        assert explicit.status_code == 200
        result = api.get("/price-stats", params={"catalog": "1206", "size_label": "M"}).json()["data"]
        assert result["resolved_filters"] == {"size": "208"}
    assert len(client.requests) == 2


@pytest.mark.parametrize("params", [{"size_label": "M"}, {"catalog": "1206", "size": "208", "size_label": "M"}])
def test_conflicting_size_arguments_fail_before_network(settings, params):
    async def handler(_):
        pytest.fail("Invalid size arguments must not call Vinted")

    client, api = api_for(settings, handler)
    with api:
        assert api.get("/search", params=params).status_code == 422
    assert not client.requests


@pytest.mark.parametrize("params", [
    {"catalog": "5", "size_label": "M"},
    {"catalog": "1206", "size_label": "XXS"},
    {"catalog": "2050,4", "size_label": "M"},
])
def test_unsupported_or_ambiguous_sizes_are_not_guessed(settings, params):
    async def handler(request):
        assert not request.url.params
        return page(taxonomy())

    client, api = api_for(settings, handler)
    with api:
        response = api.get("/search", params=params)
    assert response.status_code == 422 and response.json()["code"] == "unresolved_size"
    assert len(client.requests) == 1


def test_size_resolution_and_listing_share_the_total_deadline(settings):
    async def handler(request):
        await asyncio.sleep(0.12)
        return page(taxonomy() if not request.url.params else catalog(card()))

    settings.vinted_deadline = 0.2
    client, api = api_for(settings, handler)
    with api:
        response = api.get("/search", params={"catalog": "1206", "size_label": "M"})
    assert response.status_code == 504 and response.json()["code"] == "upstream_timeout"
    assert len(client.requests) == 2


@pytest.mark.parametrize("endpoint", ["/brands?query=nike", "/catalogs", "/sizes?catalog=1206"])
def test_reference_endpoints_require_api_key(settings, endpoint):
    async def handler(_):
        pytest.fail("Unauthenticated lookups must not call Vinted")

    client, api = api_for(settings, handler)
    with api:
        response = api.get(endpoint, headers={"X-API-Key": "wrong"})
    assert response.status_code == 401 and not client.requests


@pytest.mark.parametrize("endpoint", ["/brands?query=nike", "/catalogs", "/sizes?catalog=1206"])
def test_reference_parser_failure_is_not_reported_as_no_matches(settings, endpoint):
    async def handler(_):
        return page("<html></html>")

    _, api = api_for(settings, handler)
    with api:
        response = api.get(endpoint)
    assert response.status_code == 502 and response.json()["code"] == "upstream_format"
