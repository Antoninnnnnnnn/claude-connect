"""Tests for product-level offers_only filtering and multi-item /basket comparison (HTTP + MCP)."""

from __future__ import annotations

import json

from conftest import ADDRESS, GROCERY_ID, RESTAURANT_ID, default_handler, fixture

STORE_A = "11111111-1111-4111-8111-111111111111"
STORE_B = "22222222-2222-4222-8222-222222222222"
STORE_C = "33333333-3333-4333-8333-333333333333"

MCP_HEADERS = {"X-API-Key": "connector-key", "Accept": "application/json, text/event-stream"}


def _promo_info(text: str) -> dict:
    return {"promoBadge": {"content": {"richTextElements": [{"text": {"text": {"text": text}}}]}}}


def _instore_payload(items: list[dict]) -> dict:
    """Build a minimal valid getInStoreSearchV1 answer from catalog item dicts."""
    catalog_items = []
    for idx, spec in enumerate(items):
        row = {
            "uuid": spec["uuid"],
            "title": spec["title"],
            "price": int(round(spec["price"] * 100)),
            "sectionUuid": spec.get("section", "sec-1"),
            "subsectionUuid": spec.get("subsection", "sub-1"),
            "isSoldOut": bool(spec.get("sold_out", False)),
            "productInfo": {"productUuid": f"prod-{idx}-{spec['uuid']}"},
        }
        if spec.get("promotion"):
            row["promoInfo"] = _promo_info(spec["promotion"])
        catalog_items.append(row)
    return {
        "status": "success",
        "data": {
            "catalogSectionsMap": {
                "sec-root": [
                    {
                        "catalogSectionUUID": "sec-1",
                        "type": "VERTICAL_GRID",
                        "payload": {
                            "standardItemsPayload": {
                                "title": {"text": "Produits"},
                                "catalogItems": catalog_items,
                            }
                        },
                    }
                ]
            }
        },
    }


def _grocery_feed(store_specs: list[tuple[str, str, bool]]) -> dict:
    """Build a minimal getSearchFeedV1 answer with specified (uuid, name, is_open) stores."""
    base = fixture("search_grocery")
    template = base["data"]["feedItems"][0]
    items = []
    for sid, name, is_open in store_specs:
        entry = json.loads(json.dumps(template))
        store = entry["miniStoreWithItems"]["store"]
        store["storeUuid"] = sid
        store["title"]["text"] = name
        store["actionUrl"] = f"/fr/store/{name.lower().replace(' ', '-')}/{sid}"
        store["tracking"]["storePayload"]["storeUUID"] = sid
        store["tracking"]["storePayload"]["storeAvailablityState"] = "AVAILABLE" if is_open else "STORE_CLOSED"
        store["meta2"] = [] if is_open else [{"text": "Fermé"}]
        items.append(entry)
    base["data"]["feedItems"] = items
    base["data"]["meta"] = {"offset": len(items), "hasMore": False}
    return base


# ---- offers_only on /store/items and /search/items -------------------------------------------


def test_store_items_offers_only_filters_menu_and_query(make_api):
    raw_store = fixture("store_restaurant")
    sections = next(iter(raw_store["data"]["catalogSectionsMap"].values()))
    tagged = 0
    for section in sections:
        for item in section["payload"].get("standardItemsPayload", {}).get("catalogItems", []):
            if tagged < 2:
                item["promoInfo"] = _promo_info("1 acheté = 1 offert")
                tagged += 1

    search = _instore_payload([
        {"uuid": "a1", "title": "Frite moyenne", "price": 3.0, "promotion": "-20 %"},
        {"uuid": "a2", "title": "Grande frite", "price": 3.8},
    ])

    def handler(call):
        if call["rpc"] == "getStoreV1":
            return raw_store
        if call["rpc"] == "getInStoreSearchV1":
            return search
        return default_handler()(call)

    _, api = make_api(handler)

    all_menu = api.get("/store/items", params={"store": RESTAURANT_ID, "limit": 200}).json()["data"]
    promo_menu = api.get("/store/items", params={"store": RESTAURANT_ID, "limit": 200, "offers_only": True}).json()["data"]
    assert all_menu["count"] > promo_menu["count"] >= 1
    assert all(i.get("promotion") for i in promo_menu["items"])

    all_query = api.get("/store/items", params={"store": RESTAURANT_ID, "query": "frite", "address": ADDRESS}).json()["data"]
    promo_query = api.get(
        "/store/items",
        params={"store": RESTAURANT_ID, "query": "frite", "address": ADDRESS, "offers_only": True},
    ).json()["data"]
    assert all_query["count"] == 2
    assert [i["id"] for i in promo_query["items"]] == ["a1"]
    assert promo_query["items"][0]["promotion"] == "-20 %"


def test_search_items_offers_only_filters_across_stores(make_api):
    def instore(call):
        sid = call["body"]["storeUUIDs"][0]
        if sid == STORE_A:
            return _instore_payload([
                {"uuid": "p1", "title": "Lait demi-écrémé 1L", "price": 1.20},
                {"uuid": "p2", "title": "Lait bio 1L", "price": 1.60, "promotion": "-30 %"},
            ])
        return _instore_payload([
            {"uuid": "p3", "title": "Lait entier 1L", "price": 1.10},
        ])

    _, api = make_api(default_handler({"getInStoreSearchV1": instore}))
    all_items = api.get(
        "/search/items",
        params={"query": "lait", "address": ADDRESS, "store_ids": f"{STORE_A},{STORE_B}", "fields": "name,price,promotion"},
    ).json()["data"]
    assert all_items["count"] == 3 and all_items["stores_with_match"] == 2

    promo_items = api.get(
        "/search/items",
        params={
            "query": "lait",
            "address": ADDRESS,
            "store_ids": f"{STORE_A},{STORE_B}",
            "offers_only": True,
            "fields": "name,price,promotion",
        },
    ).json()["data"]
    assert promo_items["stores_with_match"] == 1
    assert [i["id"] for i in promo_items["items"]] == ["p2"]
    assert promo_items["items"][0]["promotion"] == "-30 %"


def test_mcp_offers_only_exposed_on_store_items_and_search_items(make_api):
    search = _instore_payload([
        {"uuid": "p1", "title": "Lait 1L", "price": 1.20},
        {"uuid": "p2", "title": "Lait bio 1L", "price": 1.50, "promotion": "Offre -25 %"},
    ])
    _, api = make_api(default_handler({"getInStoreSearchV1": search}))

    listing = api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=MCP_HEADERS).json()
    tools = {t["name"]: t for t in listing["result"]["tools"]}
    assert "offers_only" in tools["ubereats_store_items"]["inputSchema"]["properties"]
    assert "offers_only" in tools["ubereats_search_items"]["inputSchema"]["properties"]

    res = api.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "ubereats_search_items",
                "arguments": {
                    "query": "lait",
                    "address": ADDRESS,
                    "store_ids": STORE_A,
                    "offers_only": True,
                    "fields": "name,price,promotion",
                },
            },
        },
        headers=MCP_HEADERS,
    ).json()["result"]
    payload = json.loads(res["content"][0]["text"])
    assert [i["id"] for i in payload["items"]] == ["p2"]


# ---- /basket endpoint & ubereats_basket MCP tool ---------------------------------------------


def test_basket_ranks_by_matched_count_then_total_price_and_reuses_cache(make_api):
    feed = _grocery_feed([
        (STORE_A, "Carrefour Express", True),
        (STORE_B, "Monoprix", True),
        (STORE_C, "Franprix", True),
    ])

    catalog = {
        (STORE_A, "lait"): [
            {"uuid": "a-lait-soldout", "title": "Lait 1L", "price": 0.90, "sold_out": True},
            {"uuid": "a-lait-name", "title": "Riz au lait", "price": 1.00},
            {"uuid": "a-lait-exact-hi", "title": "Lait bio 1L", "price": 2.40},
            {"uuid": "a-lait-exact-lo", "title": "Lait demi-écrémé 1L", "price": 1.35, "promotion": "-10 %"},
        ],
        (STORE_A, "œufs"): [
            {"uuid": "a-oeufs", "title": "Œufs frais (6)", "price": 2.15},
        ],
        (STORE_A, "pain"): [
            {"uuid": "a-pain", "title": "Pain de mie 500g", "price": 1.60},
        ],
        # Store B also matches all 3 items, cheaper total than Store A
        (STORE_B, "lait"): [{"uuid": "b-lait", "title": "Lait 1L", "price": 1.10}],
        (STORE_B, "œufs"): [{"uuid": "b-oeufs", "title": "Œufs bio (6)", "price": 1.90}],
        (STORE_B, "pain"): [{"uuid": "b-pain", "title": "Pain complet 500g", "price": 1.25}],
        # Store C only matches 2/3 items (very cheap, but incomplete -> must rank AFTER A and B)
        (STORE_C, "lait"): [{"uuid": "c-lait", "title": "Lait 1L", "price": 0.80}],
        (STORE_C, "œufs"): [],
        (STORE_C, "pain"): [{"uuid": "c-pain", "title": "Pain 500g", "price": 0.70}],
    }

    def instore(call):
        sid = call["body"]["storeUUIDs"][0]
        q = call["body"]["userQuery"].lower()
        return _instore_payload(catalog.get((sid, q), []))

    client, api = make_api(default_handler({"getSearchFeedV1": feed, "getInStoreSearchV1": instore}))
    res = api.get("/basket", params={"address": ADDRESS, "items": "lait, oeufs, pain", "stores": 3})
    assert res.status_code == 200, res.text
    data = res.json()["data"]

    assert data["requested_items"] == ["lait", "oeufs", "pain"]
    assert data["stores_searched"] == 3 and data["count"] == 3
    # Ranked: Store B (3/3, 4.25€) > Store A (3/3, 5.10€) > Store C (2/3, 1.50€)
    assert [s["store"]["id"] for s in data["stores"]] == [STORE_B, STORE_A, STORE_C]
    assert [s["total_price"] for s in data["stores"]] == [4.25, 5.1, 1.5]
    assert [s["matched_count"] for s in data["stores"]] == [3, 3, 2]
    assert all(s["requested_count"] == 3 for s in data["stores"])
    assert data["stores"][0]["missing_items"] == []
    assert data["stores"][2]["missing_items"] == ["oeufs"]

    # Verify Store A picked exact non-sold-out cheapest milk (a-lait-exact-lo), not sold-out or "Riz au lait"
    store_a_lait = next(i for i in data["stores"][1]["matched_items"] if i["query"] == "lait")
    assert store_a_lait == {
        "query": "lait",
        "id": "a-lait-exact-lo",
        "name": "Lait demi-écrémé 1L",
        "price": 1.35,
        "unit_price": 1.35,
        "unit": "l",
        "promotion": "-10 %",
        "match": "exact",
    }

    # 3 stores * 3 items = 9 getInStoreSearchV1 calls
    instore_calls_first = client.rpcs().count("getInStoreSearchV1")
    assert instore_calls_first == 9

    # Calling /basket again with the same items hits _instore cache -> 0 new getInStoreSearchV1 calls
    res2 = api.get("/basket", params={"address": ADDRESS, "items": "lait,oeufs,pain", "stores": 3})
    assert res2.status_code == 200
    assert client.rpcs().count("getInStoreSearchV1") == instore_calls_first


def test_basket_with_store_ids_offers_only_and_include_related(make_api):
    def instore(call):
        sid = call["body"]["storeUUIDs"][0]
        q = call["body"]["userQuery"].lower()
        if sid == STORE_A and q == "lait":
            return _instore_payload([
                {"uuid": "a1", "title": "Lait 1L", "price": 1.10},
                {"uuid": "a2", "title": "Lait bio 1L", "price": 1.80, "promotion": "-25 %"},
            ])
        if sid == STORE_A and q == "beurre":
            return _instore_payload([
                {"uuid": "a3", "title": "Margarine végétale 250g", "price": 2.00},  # related only
            ])
        return _instore_payload([])

    client, api = make_api(default_handler({"getInStoreSearchV1": instore}))
    res = api.get(
        "/basket",
        params={"address": ADDRESS, "items": "lait,beurre", "store_ids": f"{STORE_A},{STORE_B}", "offers_only": True},
    )
    assert res.status_code == 200, res.text
    data = res.json()["data"]
    assert "getSearchFeedV1" not in client.rpcs()
    assert data["stores_searched"] == 2
    assert data["stores"][0]["store"]["id"] == STORE_A
    assert data["stores"][0]["matched_count"] == 1
    assert data["stores"][0]["matched_items"][0]["id"] == "a2"
    assert data["stores"][0]["missing_items"] == ["beurre"]
    assert data["stores"][1]["matched_count"] == 0

    # With include_related=True (and offers_only=False), related "Margarine" matches "beurre"
    rel = api.get(
        "/basket",
        params={"address": ADDRESS, "items": "lait,beurre", "store_ids": STORE_A, "include_related": True},
    ).json()["data"]
    assert rel["stores"][0]["matched_count"] == 2
    beurre = next(i for i in rel["stores"][0]["matched_items"] if i["query"] == "beurre")
    assert beurre["id"] == "a3" and beurre["match"] == "related"


def test_basket_pickup_open_only_busy_validation_and_partial_failure(make_api):
    feed = _grocery_feed([
        (STORE_A, "Ouvert", True),
        (STORE_B, "Fermé", False),
    ])

    def instore(call):
        sid = call["body"]["storeUUIDs"][0]
        if sid == STORE_B:
            return {"status": "failure", "data": {"message": "boom", "code": "500"}}
        return _instore_payload([{"uuid": "ok1", "title": "Lait 1L", "price": 1.25}])

    client, api = make_api(default_handler({"getSearchFeedV1": feed, "getInStoreSearchV1": instore}))

    # open_only=True skips closed STORE_B, pickup=True sends PICKUP cookie
    ok = api.get("/basket", params={"address": ADDRESS, "items": "lait", "pickup": True, "open_only": True})
    assert ok.status_code == 200
    assert ok.json()["data"]["stores_searched"] == 1
    search_call = next(c for c in client.calls if c["rpc"] == "getSearchFeedV1")
    assert "uev2.diningMode=PICKUP" in search_call["cookie"]

    # Partial failure: STORE_B fails, STORE_A succeeds -> failed_stores=1
    partial = api.get("/basket", params={"address": ADDRESS, "items": "lait", "open_only": False}).json()["data"]
    assert partial["stores_searched"] == 2 and partial["failed_stores"] == 1 and partial["count"] == 1

    # Validation errors: empty items, >15 items, stores out of 1..8
    assert api.get("/basket", params={"address": ADDRESS, "items": " , , "}).status_code == 422
    too_many = ",".join(f"item{n}" for n in range(16))
    assert api.get("/basket", params={"address": ADDRESS, "items": too_many}).status_code == 422
    assert api.get("/basket", params={"address": ADDRESS, "items": "lait", "stores": 9}).status_code == 422
    assert api.get("/basket", params={"address": ADDRESS, "items": "lait", "stores": 0}).status_code == 422

    # _heavy concurrency guard
    client._heavy = 3
    busy = api.get("/basket", params={"address": ADDRESS, "items": "lait"})
    assert busy.status_code == 503 and busy.json()["code"] == "busy" and busy.json()["retry_after"] == 10
    client._heavy = 0


def test_mcp_ubereats_basket_tool(make_api):
    def instore(call):
        sid = call["body"]["storeUUIDs"][0]
        q = call["body"]["userQuery"].lower()
        if sid == STORE_A:
            return _instore_payload([{"uuid": f"a-{q}", "title": f"{q} bio", "price": 2.0}])
        return _instore_payload([{"uuid": f"b-{q}", "title": f"{q} eco", "price": 1.1}])

    _, api = make_api(default_handler({"getInStoreSearchV1": instore}))

    listing = api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=MCP_HEADERS).json()
    tools = {t["name"]: t for t in listing["result"]["tools"]}
    assert "ubereats_basket" in tools
    schema = tools["ubereats_basket"]["inputSchema"]
    assert set(schema["required"]) == {"address", "items"}
    assert all(p.get("description") for p in schema["properties"].values())

    call = api.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "ubereats_basket",
                "arguments": {
                    "address": ADDRESS,
                    "items": "lait,pain",
                    "store_ids": f"{STORE_A},{STORE_B}",
                },
            },
        },
        headers=MCP_HEADERS,
    )
    assert call.status_code == 200, call.text
    payload = json.loads(call.json()["result"]["content"][0]["text"])
    assert payload["stores_searched"] == 2
    assert [s["store"]["id"] for s in payload["stores"]] == [STORE_B, STORE_A]
    assert [s["total_price"] for s in payload["stores"]] == [2.2, 4.0]
