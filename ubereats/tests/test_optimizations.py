"""Tests for Uber Eats bandwidth optimizations:
1. Skip catalog section lookups in /store/items when fields don't ask for category/subcategory,
   reuse cached bundle aisles for category-only fields, and share aisle page-0 cache with _section_info.
2. Skip heavy getStoreV1 in /store/items?query=... for already-known grocery stores.
3. Skip redundant _grocery_ids (SHOP) search when store types are already known or learnt via in-store search.
"""

from conftest import ADDRESS, GROCERY_ID, default_handler, fixture


def _grocery_instore_fixture(section_id: str, subsection_id: str) -> dict:
    search = fixture("instore_search")
    for sections in search["data"]["catalogSectionsMap"].values():
        for section in sections:
            section["payload"]["standardItemsPayload"]["title"] = None
            for item in section["payload"]["standardItemsPayload"]["catalogItems"]:
                item["sectionUuid"] = section_id
                item["subsectionUuid"] = subsection_id
                item["productInfo"] = {"productUuid": "p-" + item["uuid"]}
    return search


def test_store_items_skips_catalog_lookup_when_fields_omit_category(make_api):
    search = _grocery_instore_fixture("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222")
    client, api = make_api(default_handler({"getInStoreSearchV1": search}))
    res = api.get(
        "/store/items",
        params={"store": GROCERY_ID, "query": "frite", "address": ADDRESS, "fields": "name,price"},
    )
    assert res.status_code == 200 and res.json()["data"]["items"]
    assert "getCatalogPresentationV2" not in client.rpcs()


def test_aisle_page_zero_seeds_section_cache_for_later_instore_search(make_api):
    # Pick a real aisle id from store_grocery fixture
    store_data = fixture("store_grocery")["data"]
    from app import parsers as P

    aisle = P.grocery_aisles(store_data)[0]
    aisle_id = aisle["id"]
    sub_id = "22222222-2222-4222-8222-222222222222"

    page = fixture("catalog_aisle")
    page["data"]["pagingInfo"] = {"offset": 60, "hasMore": False}
    page["data"]["segmentedControlData"]["segmentedControlItems"].append(
        {"uuid": sub_id, "title": {"richTextElements": [{"text": {"text": {"text": "Sous-rayon Test"}}, "type": "text"}]}}
    )
    search = _grocery_instore_fixture(aisle_id, sub_id)
    client, api = make_api(default_handler({"getCatalogPresentationV2": page, "getInStoreSearchV1": search}))

    # 1. Browse the aisle (1 getCatalogPresentationV2 call)
    browse = api.get("/store/items", params={"store": GROCERY_ID, "category": aisle_id, "limit": 5}).json()["data"]
    assert browse["items"]
    catalog_calls_after_browse = client.rpcs().count("getCatalogPresentationV2")
    assert catalog_calls_after_browse == 1

    # 2. Search in-store matching the same aisle: _section_info hits cache -> 0 new catalog calls!
    found = api.get("/store/items", params={"store": GROCERY_ID, "query": "frite", "address": ADDRESS}).json()["data"]
    assert found["items"]
    assert all(i["category"] == aisle["name"] and i["subcategory"] == "Sous-rayon Test" for i in found["items"])
    assert client.rpcs().count("getCatalogPresentationV2") == catalog_calls_after_browse


def test_store_items_query_skips_get_store_for_known_grocery(make_api):
    search = _grocery_instore_fixture("11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222")
    client, api = make_api(default_handler({"getInStoreSearchV1": search}))
    # Pretend /search already identified GROCERY_ID as a grocery store with known coordinates
    client._store_types[GROCERY_ID] = "grocery"
    client._store_points[GROCERY_ID] = (48.8566, 2.3522)

    res = api.get(
        "/store/items",
        params={"store": GROCERY_ID, "query": "frite", "fields": "name,price"},
    ).json()["data"]
    assert res["items"]
    assert "getStoreV1" not in client.rpcs()
    assert "getCatalogPresentationV2" not in client.rpcs()


def test_search_and_search_items_skip_redundant_grocery_vertical_call(make_api):
    def feed(call):
        return fixture("search_grocery") if call["body"]["vertical"] == "SHOP" else fixture("search_feed")

    client, api = make_api(default_handler({"getSearchFeedV1": feed}))
    # First search learns types via 1 ALL + 1 SHOP call
    first = api.get("/search", params={"query": "pizza", "address": ADDRESS, "limit": 5}).json()["data"]
    assert first["stores"] and all(s["type"] == "restaurant" for s in first["stores"])
    shop_calls_1 = sum(1 for c in client.calls if c["rpc"] == "getSearchFeedV1" and c["body"]["vertical"] == "SHOP")
    assert shop_calls_1 == 1

    # Second search returning the same known stores skips the SHOP call completely
    second = api.get("/search", params={"query": "burger", "address": ADDRESS, "limit": 5}).json()["data"]
    assert second["stores"] and all(s["type"] == "restaurant" for s in second["stores"])
    shop_calls_2 = sum(1 for c in client.calls if c["rpc"] == "getSearchFeedV1" and c["body"]["vertical"] == "SHOP")
    assert shop_calls_2 == 1

    # Fresh client: /search/items without exclude_grocery learns types from getInStoreSearchV1 -> 0 SHOP calls!
    client2, api2 = make_api(default_handler({"getSearchFeedV1": feed}))
    items = api2.get("/search/items", params={"query": "frite", "address": ADDRESS, "stores": 2}).json()["data"]
    assert items["items"]
    shop_calls_items = sum(1 for c in client2.calls if c["rpc"] == "getSearchFeedV1" and c["body"]["vertical"] == "SHOP")
    assert shop_calls_items == 0
