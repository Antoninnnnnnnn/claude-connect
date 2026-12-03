import json

from conftest import ADDRESS, GROCERY_ID, RESTAURANT_ID, FakeResponse, default_handler, fixture

from app import refs


# ---- auth and validation ----------------------------------------------------------------------

def test_api_key_required(make_api):
    _, api = make_api()
    response = api.get("/search", params={"query": "sushi", "address": ADDRESS}, headers={"X-API-Key": "nope"})
    assert response.status_code == 401 and response.json()["code"] == "invalid_api_key"
    assert api.get("/health").json()["ok"] is True


def test_connector_key_also_opens_http_but_mcp_needs_it(make_api):
    _, api = make_api()
    ok = api.get("/categories", params={"address": ADDRESS}, headers={"X-API-Key": "connector-key"})
    assert ok.status_code == 200
    mcp = api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"X-API-Key": "test-key", "Accept": "application/json, text/event-stream"})
    assert mcp.status_code == 401


def test_mcp_lists_tools(make_api):
    _, api = make_api()
    response = api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                        headers={"X-API-Key": "connector-key", "Accept": "application/json, text/event-stream"})
    assert response.status_code == 200, response.text
    names = {tool["name"] for tool in response.json()["result"]["tools"]}
    assert {"ubereats_search", "ubereats_stores", "ubereats_store", "ubereats_store_items", "ubereats_item",
            "ubereats_search_items", "ubereats_address", "ubereats_categories", "ubereats_suggestions"} <= names


def test_validation_errors_are_readable(make_api):
    client, api = make_api()
    response = api.get("/search", params={"query": "sushi", "address": ADDRESS, "min_rating": 4.2})
    assert response.status_code == 422 and response.json()["code"] == "invalid_parameter"
    assert "min_rating" in response.json()["error"]
    assert api.get("/search", params={"query": "sushi"}).json()["code"] == "invalid_parameter"  # address mandatory
    assert client.calls == []


# ---- search around an address -------------------------------------------------------------------

def test_search_resolves_address_once_and_maps_filters(make_api):
    client, api = make_api()
    params = {"query": "pizza", "address": ADDRESS, "limit": 3, "min_rating": 4.5, "price_level": "€€,1",
              "offers": True, "sort": "rating"}
    first = api.get("/search", params=params)
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert data["location"]["address"] and data["location"]["latitude"]
    assert data["count"] == 3 and data["stores"][1]["is_open"] is False
    assert "status" not in data["stores"][0]  # None fields are dropped
    search = next(c for c in client.calls if c["rpc"] == "getSearchFeedV1")
    assert search["body"]["pageInfo"] == {"offset": 0, "pageSize": 20}  # chunks of >= 20: later pages extend one list
    assert search["body"]["vertical"] == "ALL"
    filters = {f["uuid"]: [o["uuid"] for o in f["options"]] for f in search["body"]["sortAndFilters"]}
    assert filters["1c7cf7ef-730f-431f-9072-26bc39f7c021"] == ["5991d63c-4d42-46bc-8301-ce224557e615"]  # sort=rating
    assert filters["b19c8978-203c-4a89-a23e-e4842febe4ff"] == ["2c7cf7ef-730f-431f-9072-26bc39f7c043"]  # 4.5
    assert len(filters["2c7cf7ef-730f-431f-9072-46bc39f7c021"]) == 2  # € and €€
    assert "33e0f7cc-8927-4dac-a92e-19a296aab097" in filters
    assert set(search["point"]) == {"latitude", "longitude"}
    # Same address and query again: address and page come from the caches.
    api.get("/search", params=params)
    api.get("/search", params={**params, "query": "sushi"})
    assert client.rpcs().count("mapsSearchV1") == 1 and client.rpcs().count("getDeliveryLocationV1") == 1
    main = [c for c in client.calls if c["rpc"] == "getSearchFeedV1" and c["body"]["vertical"] == "ALL"]
    assert len(main) == 2  # one list per distinct query (the extra "courses" lookup is counted apart)


def test_pagination_extends_one_stable_list(make_api):
    """Uber reorders between calls: pages must come from one cached list, no duplicates, no holes."""
    cards = fixture("search_feed")["data"]["feedItems"]
    served = []

    def feed(call):
        if call["body"]["vertical"] == "ALL":
            served.append(call["body"]["pageInfo"])
        answer = fixture("search_feed")
        offset = call["body"]["pageInfo"]["offset"]
        items = []
        for n in range(5):  # five distinct stores per upstream page
            item = json.loads(json.dumps(cards[0]))
            item["store"]["storeUuid"] = f"{offset + n:08d}-0000-4000-8000-000000000000"
            items.append(item)
        answer["data"]["feedItems"] = items
        answer["data"]["meta"] = {"offset": offset + 5, "hasMore": offset + 5 < 10}
        return answer

    client, api = make_api(default_handler({"getSearchFeedV1": feed}))
    first = api.get("/search", params={"query": "pizza", "address": ADDRESS, "limit": 3}).json()["data"]
    second = api.get("/search", params={"query": "pizza", "address": ADDRESS, "limit": 3, "offset": first["next_offset"]}).json()["data"]
    third = api.get("/search", params={"query": "pizza", "address": ADDRESS, "limit": 5, "offset": second["next_offset"]}).json()["data"]
    ids = [s["id"] for page in (first, second, third) for s in page["stores"]]
    assert ids == [f"{n:08d}-0000-4000-8000-000000000000" for n in range(10)]
    assert "next_offset" not in third and first["fetched_at"] == second["fetched_at"]
    assert served == [{"offset": 0, "pageSize": 20}, {"offset": 5, "pageSize": 20}]  # page 2 read from the list, not Uber


def test_chain_search_keeps_other_locations_from_the_carousel(make_api):
    feed = fixture("search_feed")
    first, *_ = feed["data"]["feedItems"]
    carousel = {"type": "REGULAR_CAROUSEL", "carousel": {"stores": [dict(first["store"], storeUuid="11111111-1111-4111-8111-111111111111")]}}
    feed["data"]["feedItems"] = [{"type": "SECTION_HEADER"}, first, {"type": "SECTION_HEADER"}, carousel, {"type": "DIVIDER"}]
    feed["data"]["meta"] = {"offset": 5, "hasMore": False}
    _, api = make_api(default_handler({"getSearchFeedV1": feed}))
    data = api.get("/search", params={"query": "burger king", "address": ADDRESS, "limit": 5}).json()["data"]
    assert [s["id"] for s in data["stores"]] == [first["store"]["storeUuid"], "11111111-1111-4111-8111-111111111111"]
    assert "next_offset" not in data


def test_latlng_address_needs_no_lookup_and_open_only_filters(make_api):
    client, api = make_api()
    data = api.get("/search", params={"query": "pizza", "address": "48.8676,2.3640", "open_only": True}).json()["data"]
    assert "mapsSearchV1" not in client.rpcs()
    assert data["location"] == {"latitude": 48.8676, "longitude": 2.364}
    assert all(store["is_open"] for store in data["stores"]) and data["count"] == 2


def test_stores_always_send_a_sort_to_avoid_the_carousel_feed(make_api):
    client, api = make_api()
    response = api.get("/stores", params={"address": ADDRESS, "limit": 10, "mode": "pickup", "include_coordinates": True})
    assert response.status_code == 200, response.text
    call = next(c for c in client.calls if c["rpc"] == "getFeedV1")
    assert call["body"]["sortAndFilters"][0]["options"][0]["uuid"] == "3c7cf7ef-730f-431f-9072-26bc39f7c022"
    assert call["body"]["pageInfo"]["pageSize"] == 20
    assert "uev2.diningMode=PICKUP" in call["cookie"]
    store = response.json()["data"]["stores"][0]
    assert store["latitude"] and store["distance_km"] is not None


def test_grocery_search_returns_matched_products(make_api):
    client, api = make_api(default_handler({"getSearchFeedV1": "search_grocery"}))
    data = api.get("/search", params={"query": "coca", "address": ADDRESS, "vertical": "grocery"}).json()["data"]
    call = next(c for c in client.calls if c["rpc"] == "getSearchFeedV1")
    assert call["body"]["vertical"] == "SHOP"
    product = data["stores"][0]["items"][0]
    assert "Coca" in product["name"] and product["price"] == 3.0


def test_categories_and_suggestions(make_api):
    _, api = make_api()
    categories = api.get("/categories", params={"address": ADDRESS}).json()["data"]
    assert categories["categories"][0] == {"name": "Kebab", "query": "Kebab"}
    suggestions = api.get("/suggestions", params={"query": "sush", "address": ADDRESS}).json()["data"]
    assert suggestions["suggestions"][0]["type"] == "store"


def test_address_candidates(make_api):
    _, api = make_api()
    data = api.get("/address", params={"query": "Place de la République Paris", "limit": 5}).json()["data"]
    assert data["count"] >= 1 and data["addresses"][0]["place_id"]
    assert all("Vapes" not in (a["name"] or "") for a in data["addresses"])  # businesses are not addresses


def test_unknown_address(make_api):
    _, api = make_api(default_handler({"mapsSearchV1": {"status": "success", "data": []}}))
    response = api.get("/stores", params={"address": "zzzz nowhere"})
    assert response.status_code == 404 and response.json()["code"] == "address_not_found"


# ---- one store --------------------------------------------------------------------------------------

def test_store_details_items_and_item_share_one_store_load(make_api):
    client, api = make_api()
    link = refs.store_link(RESTAURANT_ID, "mcdonalds-paris-republique")
    store = api.get("/store", params={"store": link, "address": "48.8676,2.3640"}).json()["data"]
    assert store["type"] == "restaurant" and store["distance_km"] < 1
    assert store["hours"][0]["hours"] and store["categories"]
    assert "aisles" not in store
    frites = api.get("/store/items", params={"store": RESTAURANT_ID, "category": "frites", "sort": "price_asc"}).json()["data"]
    assert "FRITES" in frites["category"]["name"]
    prices = [i["price"] for i in frites["items"]]
    assert prices == sorted(prices) and frites["total"] == len(frites["items"])
    everything = api.get("/store/items", params={"store": RESTAURANT_ID, "limit": 2, "include_description": False}).json()["data"]
    assert everything["count"] == 2 and everything["next_offset"] == 2 and "description" not in everything["items"][0]
    item_id = frites["items"][0]["id"]
    detail = api.get("/store/item", params={"item": item_id, "store": refs.encode_uuid(RESTAURANT_ID)}).json()["data"]
    assert detail["item"]["options"] and detail["item"]["url"].endswith(item_id)
    assert client.rpcs().count("getStoreV1") == 1
    item_call = next(c for c in client.calls if c["rpc"] == "getMenuItemV1")
    assert item_call["body"]["menuItemUuid"] == item_id and item_call["body"]["subsectionUuid"]
    assert item_call["point"]  # the store's own coordinates


def test_unknown_category_and_store(make_api):
    _, api = make_api()
    missing = api.get("/store/items", params={"store": RESTAURANT_ID, "category": "sushis"})
    assert missing.status_code == 404 and missing.json()["code"] == "category_not_found"
    assert "NOS FRITES ET SAUCES" in missing.json()["error"]  # the error lists the real names: no extra call needed
    plural = api.get("/store/items", params={"store": RESTAURANT_ID, "category": "menu burger"}).json()["data"]
    assert plural["category"]["name"] == "NOS MENUS BURGERS"
    gone = api.get("/store", params={"store": "00000000-0000-4000-8000-000000000000"})
    assert gone.status_code == 404 and gone.json()["code"] == "store_not_found"
    bad = api.get("/store", params={"store": "https://www.ubereats.com/fr/city/paris"})
    assert bad.status_code == 422 and bad.json()["code"] == "invalid_store"


def test_in_store_search_ranks_name_matches_first(make_api):
    client, api = make_api()
    data = api.get("/store/items", params={"store": RESTAURANT_ID, "query": "frite", "address": ADDRESS}).json()["data"]
    assert data["query"] == "frite" and data["items"]
    assert "FRITE" in data["items"][0]["name"]
    call = next(c for c in client.calls if c["rpc"] == "getInStoreSearchV1")
    assert call["body"]["storeUUIDs"] == [RESTAURANT_ID] and call["point"]
    assert client.rpcs().count("getStoreV1") == 1  # loaded in parallel with the address: tells which dishes are menus


def test_grocery_aisle_walks_pages_and_subaisles(make_api):
    pages = []

    def catalog(call):
        pages.append(call["body"])
        answer = fixture("catalog_aisle")
        if call["body"]["pagingInfo"]["offset"]:
            answer["data"]["pagingInfo"] = {"offset": 120, "hasMore": False}
            for section in answer["data"]["catalog"]:
                for item in section["payload"].get("standardItemsPayload", {}).get("catalogItems", []):
                    item["uuid"] = item["uuid"][:-4] + "beef"
        return answer

    client, api = make_api(default_handler({"getCatalogPresentationV2": catalog}))
    store = api.get("/store", params={"store": GROCERY_ID}).json()["data"]
    assert store["type"] == "grocery" and store["aisles"] and store["catalog_note"]
    first = api.get("/store/items", params={"store": GROCERY_ID, "category": "laitage", "limit": 3}).json()["data"]
    assert first["category"]["name"] == "Laitage et Produits Frais"
    assert {"Lait", "Œufs"} <= {s["name"] for s in first["subcategories"]}
    assert first["count"] == 3 and first["next_offset"] == 3 and "total" not in first
    more = api.get("/store/items", params={"store": GROCERY_ID, "category": "laitage", "limit": 50, "offset": 3}).json()["data"]
    assert more["count"] > 0 and more.get("next_offset") is None
    assert [p["pagingInfo"]["offset"] for p in pages] == [0, 60]  # second walk reused the cached first page
    sub = api.get("/store/items", params={"store": GROCERY_ID, "category": "laitage", "subcategory": "beurre"}).json()["data"]
    assert sub["subcategory"]["name"] == "Beurres et margarines"
    assert pages[-1]["storeFilters"]["subsectionUuids"] == [sub["subcategory"]["id"]]


# ---- across stores ----------------------------------------------------------------------------------

def test_search_items_fans_out_in_store_searches(make_api):
    client, api = make_api()
    data = api.get("/search/items", params={"query": "frite", "address": ADDRESS, "stores": 2, "per_store": 2,
                                            "sort": "price_asc", "open_only": False}).json()["data"]
    assert data["stores_searched"] == 2 and client.rpcs().count("getInStoreSearchV1") == 2
    prices = [i["price"] for i in data["items"]]
    assert prices == sorted(prices) and data["items"][0]["store"]["name"]


def test_search_items_searches_every_catalogue_in_full(make_api):
    client, api = make_api(default_handler({"getSearchFeedV1": "search_grocery"}))
    data = api.get("/search/items", params={"query": "coca", "address": ADDRESS, "vertical": "grocery", "stores": 2}).json()["data"]
    assert client.rpcs().count("getInStoreSearchV1") == 2  # not just the products Uber shows in its results
    assert data["coverage"] == "catalog" and data["stores_searched"] == 2


# ---- network behaviour ---------------------------------------------------------------------------------

def test_failure_inside_http_200_is_mapped(make_api):
    _, api = make_api(default_handler({"getSearchFeedV1": {"status": "failure", "data": {"message": "bad", "code": "400"}}}))
    response = api.get("/search", params={"query": "x", "address": ADDRESS})
    assert response.status_code == 422 and response.json()["code"] == "upstream_rejected"


def test_blocked_lines_are_rested_and_the_call_moves_on(make_api):
    seen = []

    def handler(call):
        seen.append(call["line"])
        if len(seen) == 1:
            return FakeResponse(403, b'{"status":"failure","metadata":{"botdefense":{"state":"challenge"}}}')
        return default_handler()(call)

    lines = "http://u:p_session-AAAAAA@h:1,http://u:p_session-BBBBBB@h:1"
    client, api = make_api(handler, proxy=lines, proxy_always=True)
    response = api.get("/address", params={"query": "rue"})
    assert response.status_code == 200
    assert seen[0] != seen[1] and None not in seen  # never the server IP
    health = api.get("/health").json()["data"]
    assert health["proxy_mode"] == "always" and health["traffic"]["blocked"] == 1
    assert health["proxy_pool"]["resting"] == 1


def test_sticky_line_is_reused_between_calls(make_api):
    lines = "http://u:p_session-AAAAAA@h:1,http://u:p_session-BBBBBB@h:1"
    client, api = make_api(proxy=lines, proxy_always=True)
    api.get("/stores", params={"address": ADDRESS})
    assert len({c["line"] for c in client.calls}) == 1


def test_proxy_always_without_pool_refuses_direct(make_api):
    client, api = make_api(proxy_always=True)
    response = api.get("/address", params={"query": "rue"})
    assert response.status_code == 503 and response.json()["code"] == "no_proxy"
    assert client.calls == []


def test_direct_block_switches_to_pool(make_api):
    seen = []

    def handler(call):
        seen.append(call["line"])
        if call["line"] is None:
            return FakeResponse(403, b"<html>captcha</html>")
        return default_handler()(call)

    _, api = make_api(handler, proxy="http://u:p_session-AAAAAA@h:1")
    assert api.get("/address", params={"query": "rue"}).status_code == 200
    assert seen[0] is None and seen[1] is not None


def test_every_attempt_blocked(make_api):
    _, api = make_api(lambda call: FakeResponse(429, b""), proxy="http://u:p_session-AAAAAA@h:1,http://u:p_session-BBBBBB@h:1",
                      proxy_always=True)
    response = api.get("/address", params={"query": "rue"})
    assert response.status_code == 503 and response.json()["code"] == "blocked"
    assert response.headers["Retry-After"] == "60"


def test_network_errors_retry_then_report(make_api):
    _, api = make_api(lambda call: ConnectionError("boom"))
    response = api.get("/address", params={"query": "rue"})
    assert response.status_code == 502 and response.json()["code"] == "upstream_unavailable"


def test_traffic_is_logged(make_api, tmp_path, monkeypatch):
    monkeypatch.setenv("TRAFFIC_LOG_DIR", str(tmp_path))
    _, api = make_api()
    api.get("/address", params={"query": "rue"})
    api.get("/address", params={"query": "rue"})
    rows = [json.loads(line) for f in tmp_path.glob("traffic-*.jsonl") for line in f.read_text().splitlines()]
    assert [r["status"] for r in rows] == [200, "cache"] and rows[0]["svc"] == "ubereats" and rows[0]["kind"] == "address"


def test_aisle_request_mode_falls_back_and_is_remembered(make_api):
    sent = []

    def catalog(call):
        sent.append("sectionTypes" in call["body"]["storeFilters"])
        if "sectionTypes" in call["body"]["storeFilters"]:  # this store only answers the plain form
            return {"status": "success", "data": {"catalog": [{"type": "EMPTY_STATE", "payload": {}}], "pagingInfo": {"hasMore": False}}}
        answer = fixture("catalog_aisle")
        answer["data"]["pagingInfo"] = {"offset": 60, "hasMore": False}
        return answer

    _, api = make_api(default_handler({"getCatalogPresentationV2": catalog}))
    first = api.get("/store/items", params={"store": GROCERY_ID, "category": "laitage"}).json()["data"]
    assert first["count"] > 0 and sent == [True, False]
    api.get("/store/items", params={"store": GROCERY_ID, "category": "laitage", "subcategory": "lait"})
    assert sent[2:] == [False]  # aisle page from cache, sub-aisle in the remembered mode: no empty round trip


# ---- relevance fixes ----------------------------------------------------------------------------

def test_trademark_signs_do_not_break_word_matching():
    from app import parsers as P
    assert P.terms("BIG MAC™ - Menu®") == ["big", "mac", "menu"]


def test_price_sort_runs_inside_each_match_level(make_api):
    _, api = make_api()
    items = api.get("/store/items", params={"store": RESTAURANT_ID, "query": "frite", "sort": "price_asc"}).json()["data"]["items"]
    levels = [i["match"] for i in items]
    assert levels == sorted(levels, key=["exact", "name", "partial", "related"].index)  # real fries before sauces
    for level in set(levels):
        prices = [i["price"] for i in items if i["match"] == level]
        assert prices == sorted(prices)
    assert items[0]["match"] == "exact" and "SAUCE" not in items[0]["name"]


def test_unit_price_and_menu_kind():
    from app import parsers as P
    item = P.catalog_item({"uuid": "u", "title": "Nutella - Pâte à tartiner (825g)", "price": 856})
    assert (item["unit_price"], item["unit"]) == (10.38, "kg")
    assert P.catalog_item({"uuid": "u", "title": "Coca (6 x 33cl)", "price": 400})["unit_price"] == 2.02
    assert P.catalog_item({"uuid": "u", "title": "MENU BIG MAC", "price": 1210})["kind"] == "menu"
    assert P.catalog_item({"uuid": "u", "title": "BIG MAC", "price": 795})["kind"] is None


def test_scheduling_text_is_a_status_not_an_offer():
    from app import parsers as P
    card = fixture("search_feed")["data"]["feedItems"][0]["store"]
    card["meta2"] = [{"text": "Ouvre à 18:15 • Organisez à l'avance"}, {"text": "-20 %"}]
    parsed = P.store_card(card)
    assert "-20 %" in parsed["offers"] and not any("Ouvre" in o for o in parsed["offers"])
    assert "Ouvre à 18:15" in parsed["status"] and parsed["is_open"] is False


def test_geocoder_refuses_a_homonym_in_another_town(make_api):
    maps = {"status": "success", "data": [{"id": "x1", "provider": "google_places", "addressLine1": "Place François Mitterrand",
                                            "addressLine2": "Mézidon Vallée d'Auge, France"}]}
    client, api = make_api(default_handler({"mapsSearchV1": maps}))
    response = api.get("/stores", params={"address": "Place François Mitterrand, Lisieux"})
    assert response.status_code == 422 and response.json()["code"] == "address_ambiguous"
    assert "Mézidon" in response.json()["error"] and "getDeliveryLocationV1" not in client.rpcs()
    ok = api.get("/stores", params={"address": "Place François Mitterrand, Mézidon, 14270"})
    assert ok.status_code == 200


def test_empty_zone_is_reported(make_api):
    empty = {"status": "success", "data": {"feedItems": [], "meta": {"hasMore": False}}}
    _, api = make_api(default_handler({"getFeedV1": empty}))
    data = api.get("/stores", params={"address": ADDRESS}).json()["data"]
    assert data["count"] == 0 and "zone non couverte" in data["note"]


def test_search_is_case_insensitive_for_the_cache(make_api):
    client, api = make_api()
    api.get("/search", params={"query": "Pizza", "address": ADDRESS})
    api.get("/search", params={"query": "pizza", "address": ADDRESS})
    main = [c for c in client.calls if c["rpc"] == "getSearchFeedV1" and c["body"]["vertical"] == "ALL"]
    assert len(main) == 2  # one list per distinct query (the extra "courses" lookup is counted apart)  # one page + its completion, not four


def test_dish_comparison_picks_stores_by_chain_search(make_api):
    client, api = make_api()
    api.get("/search/items", params={"query": "frite", "address": ADDRESS, "store_query": "mcdonald's", "stores": 1})
    search = next(c for c in client.calls if c["rpc"] == "getSearchFeedV1")
    assert search["body"]["userQuery"] == "mcdonald's"
    n = len(client.calls)
    data = api.get("/search/items", params={"query": "frite", "address": ADDRESS, "store_ids": RESTAURANT_ID}).json()["data"]
    assert data["stores_searched"] == 1 and data["items"][0]["store"]["id"] == RESTAURANT_ID
    assert not any(c["rpc"] == "getSearchFeedV1" for c in client.calls[n:])


def test_mcp_tools_are_flat_and_light(make_api):
    _, api = make_api()
    headers = {"X-API-Key": "connector-key", "Accept": "application/json, text/event-stream"}
    listing = api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=headers)
    tools = {t["name"]: t for t in listing.json()["result"]["tools"]}
    search = tools["ubereats_search"]
    assert "outputSchema" not in search and "request" not in search["inputSchema"]["properties"]
    assert set(search["inputSchema"]["required"]) == {"query", "address"}
    assert all(p.get("description") for p in search["inputSchema"]["properties"].values())
    assert len(json.dumps(listing.json())) < 30000
    call = api.post("/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
        "name": "ubereats_search", "arguments": {"query": "pizza", "address": ADDRESS}}}, headers=headers)
    result = call.json()["result"]
    assert "structuredContent" not in result and json.loads(result["content"][0]["text"])["stores"]
    assert api.post("/mcp", json={}, headers={"X-API-Key": "x"}).json()["code"] == "invalid_api_key"


def maps(*rows):
    return {"status": "success", "data": [{"id": f"p{n}", "provider": "google_places", "addressLine1": line1, "addressLine2": line2,
                                           "categories": ["route", "street"]} for n, (line1, line2) in enumerate(rows)]}


def test_address_without_commune_is_ambiguous_across_towns(make_api):
    rows = maps(("Rue de la République", "Vanves, France"), ("Rue de la République", "Lisieux, France"), ("Rue de la République", "Lyon, France"))
    client, api = make_api(default_handler({"mapsSearchV1": rows}))
    response = api.get("/stores", params={"address": "rue de la République"})
    assert response.status_code == 422 and response.json()["code"] == "address_ambiguous"
    assert [c["address"] for c in response.json()["candidates"]][:2] == ["Vanves, France", "Lisieux, France"]
    assert "getDeliveryLocationV1" not in client.rpcs()
    assert api.get("/stores", params={"address": "rue de la République Lisieux"}).status_code == 200  # commune in the text
    assert any(c["body"].get("placeId") == "p1" for c in client.calls)  # the Lisieux candidate, not the first one


def test_place_id_is_accepted_as_address(make_api):
    client, api = make_api()
    assert api.get("/stores", params={"address": "place:ChIJabc"}).status_code == 200
    assert "mapsSearchV1" not in client.rpcs() and client.calls[0]["body"]["placeId"] == "ChIJabc"


def test_businesses_do_not_make_an_address_ambiguous(make_api):
    rows = maps(("Rocques", "Calvados, France"))
    rows["data"].append({"id": "x", "provider": "google_places", "addressLine1": "Rocques Marie-Christine",
                         "addressLine2": "Paris, France", "categories": ["place"]})
    _, api = make_api(default_handler({"mapsSearchV1": rows}))
    assert api.get("/stores", params={"address": "Rocques"}).status_code == 200


def test_query_matching_drops_unrelated_items_unless_asked(make_api):
    _, api = make_api()
    data = api.get("/store/items", params={"store": RESTAURANT_ID, "query": "frite", "limit": 200}).json()["data"]
    assert data["items"] and all(i["match"] != "related" for i in data["items"])
    related = api.get("/store/items", params={"store": RESTAURANT_ID, "query": "frite", "include_related": True, "limit": 200}).json()["data"]
    assert related["count"] >= data["count"]


def test_typo_and_category_matching():
    from app import parsers as P
    assert P.match_level("pizza margherita", "MARGHARITA", "PIZZAS") == "partial"
    assert P.match_level("pizza margherita", "Pizza Margherita") == "exact"
    assert P.match_level("big mac", "Buffalo Burger", "Burgers") == "related"
    assert P.match_level("lait", "Lait demi-écrémé (1L)") == "exact"
    assert P.match_level("lait", "Riz au lait") == "name" and P.match_level("lait", "Fromage de chèvre au lait") == "name"
    assert P.match_level("frites", "Sauce pour les frites") == "name" and P.match_level("frites", "Grande frite") == "exact"


def test_item_gets_category_and_kind_from_the_menu(make_api):
    _, api = make_api()
    listing = api.get("/store/items", params={"store": RESTAURANT_ID, "category": "menus burgers", "limit": 1}).json()["data"]
    item_id = listing["items"][0]["id"]
    detail = api.get("/store/item", params={"item": item_id, "store": RESTAURANT_ID}).json()["data"]["item"]
    assert detail["kind"] == "menu" and detail["category"] == "NOS MENUS BURGERS"


def test_store_items_with_a_query_never_build_a_fake_store_link(make_api):
    _, api = make_api()
    data = api.get("/store/items", params={"store": RESTAURANT_ID, "query": "frite", "address": ADDRESS}).json()["data"]
    assert "/store/store/" not in json.dumps(data)
    assert data["store"]["name"].startswith("McDonald") and data["store"]["url"].startswith("https://www.ubereats.com/fr/store/mcdonalds-")


def test_fees_are_opt_in_and_filterable(make_api):
    feed = fixture("search_feed")
    feed["data"]["feedItems"][0]["store"]["meta"].append({"text": "Frais de livraison : 0,00 €", "badgeType": "FARE",
                                                           "badgeData": {"fare": {"deliveryFee": "Frais de livraison : 0,00 €"}}})
    client, api = make_api(default_handler({"getSearchFeedV1": feed}))
    plain = api.get("/search", params={"query": "pizza", "address": ADDRESS}).json()["data"]
    assert "delivery_fee" not in plain["stores"][0] and "fees_note" not in plain
    fees = api.get("/search", params={"query": "pizza", "address": ADDRESS, "include_fees": True, "max_delivery_fee": 0}).json()["data"]
    assert fees["stores"][0]["delivery_fee"] == 0.0 and "visiteurs sans compte" in fees["fees_note"]
    sent = [c for c in client.calls if c["rpc"] == "getSearchFeedV1"][-1]["body"]["sortAndFilters"]
    assert {"uuid": "2c7cf7ef-730f-431f-9072-27bc39f7c021", "options": [{"uuid": "2c7cf7ef-730f-431f-9072-26bc39f7c022"}]} in sent
    assert api.get("/search", params={"query": "x", "address": ADDRESS, "max_delivery_fee": 1}).status_code == 422


def test_rate_limit_per_key(make_api):
    _, api = make_api(rate_limit=3)
    codes = [api.get("/categories", params={"address": ADDRESS}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    assert api.get("/categories", params={"address": ADDRESS}).json()["code"] == "rate_limited"


def test_skill_key_opens_http_but_not_mcp(make_api):
    _, api = make_api(skill_key="skill-key")
    assert api.get("/categories", params={"address": ADDRESS}, headers={"X-API-Key": "skill-key"}).status_code == 200
    mcp = api.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers={"X-API-Key": "skill-key", "Accept": "application/json, text/event-stream"})
    assert mcp.status_code == 401


def test_comparison_by_store_ids_runs_searches_in_parallel(make_api):
    client, api = make_api()
    ids = f"{RESTAURANT_ID},{GROCERY_ID}"
    data = api.get("/search/items", params={"query": "frite", "address": ADDRESS, "store_ids": ids, "sort": "price_desc"}).json()["data"]
    assert data["stores_searched"] == 2 and client.rpcs().count("getInStoreSearchV1") == 2
    prices = [i["price"] for i in data["items"]]
    assert prices == sorted(prices, reverse=True)


def test_unit_price_reads_sizes_anywhere_and_eggs_per_piece():
    from app import parsers as P
    assert P.unit_price("Lait viva 1l", 2.35) == (2.35, "l")
    assert P.unit_price("Coca Zero 33cl", 1.5) == (4.55, "l")
    assert P.unit_price("Coca (6 x 33cl)", 4.0) == (2.02, "l")
    assert P.unit_price("Pâtes 500 g", 1.5) == (3.0, "kg")
    assert P.unit_price("Oeufs frais (6)", 2.3) == (0.38, "piece") and P.unit_price("Oeufs x30", 6) == (0.2, "piece")
    assert P.unit_price("Baguette", 1.1) is None


def test_suspect_unit_price_is_flagged_and_sorted_last():
    from app import parsers as P
    from app.ue_client import rank
    items = [{"name": n, "price": p, "unit_price": u, "unit": "l", "match": "exact"}
             for n, p, u in [("a", 3.9, 3.9), ("b", 4.2, 4.2), ("c", 4.5, 4.5), ("d", 4.0, 4.0), ("six", 2.95, 0.49)]]
    P.flag_suspect_unit_prices(items)
    assert [i["name"] for i in items if i.get("unit_price_suspect")] == ["six"]
    assert rank(items, "unit_price_asc")[-1]["name"] == "six"


def test_unit_sort_groups_units_and_unit_filter(make_api):
    from app.ue_client import rank
    mixed = [{"unit": "kg", "unit_price": 4.11, "match": "exact"}, {"unit": "l", "unit_price": 4.19, "match": "exact"},
             {"unit": "l", "unit_price": 1.2, "match": "exact"}]
    assert [(i["unit"], i["unit_price"]) for i in rank(mixed, "unit_price_asc")] == [("kg", 4.11), ("l", 1.2), ("l", 4.19)]
    _, api = make_api()
    data = api.get("/store/items", params={"store": RESTAURANT_ID, "unit": "kg"}).json()["data"]
    assert data["count"] == 0


def test_fields_shrinks_items_and_hint_on_empty(make_api):
    _, api = make_api()
    data = api.get("/store/items", params={"store": RESTAURANT_ID, "limit": 3, "fields": "name,price"}).json()["data"]
    assert all(set(i) <= {"id", "name", "price"} for i in data["items"])
    assert "description" not in api.get("/store/items", params={"store": RESTAURANT_ID, "limit": 1}).json()["data"]["items"][0]
    none = api.get("/store/items", params={"store": RESTAURANT_ID, "query": "sushi", "address": ADDRESS}).json()["data"]
    assert none["count"] == 0 and "include_related" in none["hint"]
    empty = api.get("/search/items", params={"query": "zzzz", "address": ADDRESS, "store_ids": RESTAURANT_ID}).json()["data"]
    assert empty["count"] == 0 and "include_related" in empty["hint"]
    chain = api.get("/search/items", params={"query": "zzzz", "address": ADDRESS, "stores": 1}).json()["data"]
    assert "store_query" in chain["hint"]


def test_only_french_places_are_candidates(make_api):
    rows = {"status": "success", "data": [
        {"id": "j", "provider": "google_places", "addressLine1": "10 Rivoli Avenue", "addressLine2": "Spanish Town, Jamaïque", "categories": ["street"]},
        {"id": "f", "provider": "google_places", "addressLine1": "10 Rue de Rivoli", "addressLine2": "Paris, France", "categories": ["street"]}]}
    client, api = make_api(default_handler({"mapsSearchV1": rows}))
    assert api.get("/stores", params={"address": "10 rue de Rivoli, Paris"}).status_code == 200
    assert any(c["body"].get("placeId") == "f" for c in client.calls)
    assert client.calls[0]["body"]["query"] == "10 rue de Rivoli, Paris, France"
    listed = api.get("/address", params={"query": "rivoli"}).json()["data"]["addresses"]
    assert [a["place_id"] for a in listed] == ["f"]


def test_a_lone_place_name_with_a_postal_code_must_match_a_commune(make_api):
    rows = {"status": "success", "data": [{"id": "r", "provider": "google_places", "addressLine1": "Route de Rocques",
                                            "addressLine2": "Ouilly-le-Vicomte, France", "categories": ["route"]}]}
    _, api = make_api(default_handler({"mapsSearchV1": rows}))
    response = api.get("/stores", params={"address": "Rocques 14100"})
    assert response.status_code == 422 and response.json()["code"] == "address_ambiguous"
    assert api.get("/stores", params={"address": "Route de Rocques 14100 Ouilly-le-Vicomte"}).status_code == 200


def test_open_at_uses_paris_hours(make_api):
    _, api = make_api()
    store = api.get("/store", params={"store": RESTAURANT_ID, "open_at": "mardi 12:00"}).json()["data"]
    assert store["timezone"] == "Europe/Paris"
    assert store["open_at_check"] == {"day": "mardi", "time": "12:00", "is_open": True}
    assert api.get("/store", params={"store": RESTAURANT_ID, "open_at": "midi"}).status_code == 422


def test_menu_duplicates_in_other_categories_are_marked_as_menu():
    from app import parsers as P
    raw = fixture("store_restaurant")["data"]
    sections = next(iter(raw["catalogSectionsMap"].values()))
    menus = next(s for s in sections if "MENUS BURGERS" in s["payload"]["standardItemsPayload"]["title"]["text"])
    menu_row = menus["payload"]["standardItemsPayload"]["catalogItems"][0]
    twin = dict(menu_row, uuid="99999999-0000-4000-8000-000000000000", title=menu_row["title"])
    shelf = next(s for s in sections if s["type"] == "HORIZONTAL_GRID")
    shelf["payload"]["standardItemsPayload"]["catalogItems"].append(twin)
    bundle = P.store_bundle(raw)
    assert bundle["items"][twin["uuid"]]["kind"] == "menu"
    alone = dict(menu_row, uuid="88888888-0000-4000-8000-000000000000", price=menu_row["price"] - 300)
    shelf["payload"]["standardItemsPayload"]["catalogItems"].append(alone)
    assert P.store_bundle(raw)["items"][alone["uuid"]].get("kind") != "menu"  # same name, other price: a dish on its own


def test_a_town_name_resolves_to_the_town(make_api):
    rows = {"status": "success", "data": [
        {"id": "town", "provider": "google_places", "addressLine1": "Lisieux", "addressLine2": "France", "categories": ["geography"]},
        {"id": "biz", "provider": "google_places", "addressLine1": "France Travail", "addressLine2": "Avenue X, Lisieux, France", "categories": ["place"]}]}
    client, api = make_api(default_handler({"mapsSearchV1": rows}))
    assert api.get("/stores", params={"address": "Lisieux"}).status_code == 200
    assert any(c["body"].get("placeId") == "town" for c in client.calls)
    assert [a["place_id"] for a in api.get("/address", params={"query": "Lisieux"}).json()["data"]["addresses"]] == ["town"]



# ---- 2026-12-03 review ----------------------------------------------------------------------------

def test_failed_catalogue_search_falls_back_to_shown_products_and_says_so(make_api):
    def handler(call):
        if call["rpc"] == "getInStoreSearchV1":
            return {"status": "failure", "data": {"message": "boom", "code": "500"}}
        return default_handler({"getSearchFeedV1": "search_grocery"})(call)

    _, api = make_api(handler)
    data = api.get("/search/items", params={"query": "coca", "address": ADDRESS, "vertical": "grocery", "stores": 2}).json()["data"]
    assert data["coverage"] == "partial" and data["count"] >= 1


def test_ligature_is_sent_to_uber_and_matches_both_spellings(make_api):
    from app import parsers as P
    assert P.upstream_text("oeufs frais, boeuf, coeur") == "œufs frais, bœuf, cœur" and P.upstream_text("moelleux") == "moelleux"
    assert P.match_level("oeufs", "L'Oeuf de nos Villages - Œufs frais (6)") == "exact"
    assert P.match_level("œufs", "Oeufs bio gros x6") == "exact" and P.match_level("oeufs", "Boîte d'œufs (30)") == "exact"
    client, api = make_api()
    api.get("/search", params={"query": "oeufs", "address": ADDRESS})
    assert [c for c in client.calls if c["rpc"] == "getSearchFeedV1"][0]["body"]["userQuery"] == "œufs"
    api.get("/store/items", params={"store": RESTAURANT_ID, "query": "oeufs", "address": ADDRESS})
    assert [c for c in client.calls if c["rpc"] == "getInStoreSearchV1"][-1]["body"]["userQuery"] == "œufs"


def test_grocery_products_get_their_aisle_from_the_section_page(make_api):
    search = fixture("instore_search")
    for sections in search["data"]["catalogSectionsMap"].values():
        for section in sections:
            payload = section["payload"]["standardItemsPayload"]
            payload["title"] = None
            for item in payload["catalogItems"]:
                item["sectionUuid"] = "11111111-1111-4111-8111-111111111111"
                item["subsectionUuid"] = "22222222-2222-4222-8222-222222222222"
                item["productInfo"] = {"productUuid": "p-" + item["uuid"]}  # a supermarket product
    page = fixture("catalog_aisle")
    crumb = lambda name: {"title": {"richTextElements": [{"text": {"text": {"text": name}}, "type": "text"}]}}  # noqa: E731
    page["data"]["breadcrumbs"] = {"breadcrumbItems": [crumb("Laitage et Produits Frais"), crumb("Lait"), crumb("Beurres")]}  # aisle, then its sub-aisles
    page["data"]["segmentedControlData"]["segmentedControlItems"].append(
        {"uuid": "22222222-2222-4222-8222-222222222222", "title": {"richTextElements": [{"text": {"text": {"text": "Lait"}}, "type": "text"}]}})
    client, api = make_api(default_handler({"getInStoreSearchV1": search, "getCatalogPresentationV2": page}))
    data = api.get("/store/items", params={"store": GROCERY_ID, "query": "frite", "address": ADDRESS}).json()["data"]
    assert data["items"] and all(i["category"] == "Laitage et Produits Frais" and i["subcategory"] == "Lait" for i in data["items"])
    again = api.get("/store/items", params={"store": GROCERY_ID, "query": "frite", "address": ADDRESS, "limit": 2}).json()["data"]
    assert all(i["category"] for i in again["items"])
    sections = [c for c in client.calls if c["rpc"] == "getCatalogPresentationV2"]
    assert len(sections) <= 2  # one distinct section: resolved once, then cached (second call may retry the other mode)


def P_aisles(raw):
    from app import parsers as P
    return {a["id"]: a["name"] for a in P.store_bundle(raw)["aisles"]}


def test_storefront_shelves_have_distinct_names_ids_and_items(make_api):
    from app import parsers as P
    raw = fixture("store_grocery")["data"]
    sections = next(iter(raw["catalogSectionsMap"].values()))
    shelf = next(s for s in sections if s["type"] == "HORIZONTAL_GRID")
    for n in range(3):  # three untitled one-item shelves, as on Monop'
        extra = json.loads(json.dumps(shelf))
        extra["catalogSectionUUID"] = None
        extra["payload"]["standardItemsPayload"]["title"] = None
        extra["payload"]["standardItemsPayload"]["catalogItems"] = [dict(extra["payload"]["standardItemsPayload"]["catalogItems"][0], uuid=f"0000000{n}-0000-4000-8000-000000000000")]
        sections.append(extra)
    shelf["catalogSectionUUID"] = None
    bundle = P.store_bundle(raw)
    names = [c["name"] for c in bundle["categories"]]
    ids = [c["id"] for c in bundle["categories"]]
    assert all(ids) and len(ids) == len(set(ids)) and names.count("Sélection") == 1
    selection = next(c for c in bundle["categories"] if c["name"] == "Sélection")
    assert selection["item_count"] == len(selection["_items"]) >= 3


def test_store_items_by_shelf_id_returns_the_shelf(make_api):
    raw = fixture("store_grocery")
    sections = next(iter(raw["data"]["catalogSectionsMap"].values()))
    next(s for s in sections if s["type"] == "HORIZONTAL_GRID")["catalogSectionUUID"] = None
    def handler(call):
        return raw if call["rpc"] == "getStoreV1" else default_handler()(call)
    _, api = make_api(handler)
    store = api.get("/store", params={"store": GROCERY_ID}).json()["data"]
    entry = store["storefront"][0]
    assert entry["id"].startswith("shelf:") and entry["name"]
    items = api.get("/store/items", params={"store": GROCERY_ID, "category": entry["id"]}).json()["data"]
    assert items["count"] == entry["item_count"] > 0 and items["category"]["id"] == entry["id"]


def test_open_at_accepts_french_times():
    from app.ue_client import UberEatsClient
    hours = [{"days": "Tous les jours", "hours": ["08:00-23:30"]}]
    for text, expected in (("23h", "23:00"), ("23h30", "23:30"), ("9h", "09:00"), ("samedi 23h", "23:00"), ("23 h", "23:00"), ("23:00", "23:00")):
        assert UberEatsClient._open_check(hours, text)["time"] == expected
    assert UberEatsClient._open_check(hours, "samedi 23h")["day"] == "samedi"
    for bad in ("9", "25h", "midi", "23h75"):
        try:
            UberEatsClient._open_check(hours, bad)
            raise AssertionError(bad)
        except Exception as exc:
            assert getattr(exc, "code", "") == "invalid_parameter"


def test_cuisine_queries_are_french_masculine():
    from app import parsers as P
    assert [P.cuisine_query(t) for t in ("Indienne", "Végétarienne", "Mexicaine", "Italienne", "Thaïlandaise", "Grecque", "Burgers", "Fast\xa0food", "Ailes de poulet")] == \
        ["indien", "végétarien", "mexicain", "italien", "thaïlandais", "grec", "Burgers", "Fast food", "Ailes de poulet"]


def test_hints_for_empty_address_and_unknown_fields(make_api):
    _, api = make_api(default_handler({"mapsSearchV1": {"status": "success", "data": []}}))
    data = api.get("/address", params={"query": "1 rue de la gare"}).json()["data"]
    assert data["count"] == 0 and "commune" in data["hint"]
    _, api = make_api()
    items = api.get("/store/items", params={"store": RESTAURANT_ID, "limit": 2, "fields": "name,price,foo"}).json()["data"]
    assert "foo" in items["hint"] and "unit_price" in items["hint"] and "name" not in items["hint"].split("Champs inconnus ignorés :")[1].split(".")[0]
    assert "hint" not in api.get("/store/items", params={"store": RESTAURANT_ID, "limit": 2, "fields": "name,price"}).json()["data"]


def test_store_type_name_match_and_exclude_grocery(make_api):
    feed = fixture("search_grocery")  # two supermarkets with their products
    for row in feed["data"]["feedItems"]:
        for item in row["miniStoreWithItems"]["standardItemsPayload"]["catalogItems"]:
            item["productInfo"] = {"productUuid": "p-" + item["uuid"]}
    _, api = make_api(default_handler({"getSearchFeedV1": feed}))
    stores = api.get("/search", params={"query": "coca", "address": ADDRESS, "vertical": "grocery"}).json()["data"]["stores"]
    assert all(s["type"] == "grocery" for s in stores)
    assert stores[0]["name_match"] is False
    named = api.get("/search", params={"query": stores[0]["name"].split()[0], "address": ADDRESS, "vertical": "grocery"}).json()["data"]["stores"]
    assert named[0]["name_match"] is True
    both = api.get("/search/items", params={"query": "coca", "address": ADDRESS, "vertical": "grocery", "exclude_grocery": True}).json()["data"]
    assert both["count"] == 0 and both["stores_searched"] == 0  # the supermarkets are left out, the list itself is Uber's


def test_store_type_is_filled_from_the_grocery_vertical(make_api):
    shop = fixture("search_grocery")  # the stores Uber lists in its courses vertical
    def feed(call):
        return shop if call["body"]["vertical"] == "SHOP" else fixture("search_feed")
    client, api = make_api(default_handler({"getSearchFeedV1": feed}))
    groceries = {r["store"]["storeUuid"] for r in shop["data"]["feedItems"] for r in [r["miniStoreWithItems"]]}
    cards = fixture("search_feed")["data"]["feedItems"]
    cards[0]["store"]["storeUuid"] = next(iter(groceries))  # one result is a supermarket Uber also lists in courses
    def mixed(call):
        if call["body"]["vertical"] == "SHOP":
            return shop
        answer = fixture("search_feed")
        answer["data"]["feedItems"][0]["store"]["storeUuid"] = next(iter(groceries))
        return answer
    client, api = make_api(default_handler({"getSearchFeedV1": mixed}))
    stores = api.get("/search", params={"query": "pizza", "address": ADDRESS}).json()["data"]["stores"]
    assert [s["type"] for s in stores] == ["grocery", "restaurant", "restaurant"]
    only = api.get("/search", params={"query": "pizza", "address": ADDRESS, "vertical": "grocery"}).json()["data"]["stores"]
    assert all(s["type"] == "grocery" for s in only)


def test_parallel_calls_spread_over_several_lines_and_sequential_ones_stay_on_one(make_api):
    import asyncio
    lines = "http://u:p_session-AAAAAA@h:1,http://u:p_session-BBBBBB@h:1,http://u:p_session-CCCCCC@h:1,http://u:p_session-DDDDDD@h:1"
    client, api = make_api(proxy=lines, proxy_always=True)
    api.get("/address", params={"query": "rue a"})
    api.get("/address", params={"query": "rue b"})
    assert len({c["line"] for c in client.calls}) == 1  # sequential: one warm connection
    async def burst():
        return await asyncio.gather(*(client.addresses(query=f"rue {n}") for n in range(8)))
    asyncio.run(burst()) if False else None  # the TestClient owns the loop: exercise the picker directly
    async def pick_many():
        picks = [await client._pick() for _ in range(8)]
        return [line for _, line in picks]
    loop = asyncio.new_event_loop()
    try:
        chosen = loop.run_until_complete(pick_many())
    finally:
        loop.close()
    assert 2 <= len(set(chosen)) <= 4 and max(chosen.count(l) for l in set(chosen)) <= 3


def test_too_many_comparisons_in_flight_get_a_json_busy(make_api):
    client, api = make_api()
    client._heavy = 3
    response = api.get("/search/items", params={"query": "frite", "address": ADDRESS})
    assert response.status_code == 503 and response.json()["code"] == "busy" and response.json()["retry_after"] == 10


def test_a_slow_call_is_doubled_on_another_line_and_the_first_answer_wins(make_api):
    import time as _t
    lines = "http://u:p_session-AAAAAA@h:1,http://u:p_session-BBBBBB@h:1"
    seen = []

    async def slow_first(call):
        return None

    def handler(call):
        seen.append(call["line"])
        return default_handler()(call)

    client, api = make_api(handler, proxy=lines, proxy_always=True, hedge_after=0.05)
    original = client._new_session

    class SlowSession:
        def __init__(self, inner, delay):
            self.inner, self.delay = inner, delay

        async def post(self, *a, **k):
            import asyncio
            await asyncio.sleep(self.delay)
            return await self.inner.post(*a, **k)

        async def close(self):
            return None

    first = {"done": False}

    def new_session(proxy):
        inner = original(proxy)
        delay = 0.6 if not first["done"] else 0.0
        first["done"] = True  # only the first session (the first line) is slow
        return SlowSession(inner, delay)

    client._new_session = new_session
    started = _t.time()
    response = api.get("/address", params={"query": "rue de la gare"})
    assert response.status_code == 200
    assert _t.time() - started < 0.5, "the fast duplicate on the other line should have answered first"
    assert client.health_status()["traffic"]["hedged"] == 1 and len(seen) == 1  # the slow original was cancelled


def test_aisle_mode_is_learnt_on_one_section_before_the_others(make_api):
    modes = []

    def catalog(call):
        collection = "sectionTypes" in call["body"]["storeFilters"]
        modes.append(collection)
        if collection:
            return {"status": "success", "data": {"catalog": [{"type": "EMPTY_STATE", "payload": {}}], "pagingInfo": {"hasMore": False}}}
        page = fixture("catalog_aisle")
        page["data"]["breadcrumbs"] = {"breadcrumbItems": [{"title": {"richTextElements": [{"text": {"text": {"text": "Aisle"}}, "type": "text"}]}}]}
        return page

    search = fixture("instore_search")
    n = 0
    for sections in search["data"]["catalogSectionsMap"].values():
        for section in sections:
            section["payload"]["standardItemsPayload"]["title"] = None
            for item in section["payload"]["standardItemsPayload"]["catalogItems"]:
                item["sectionUuid"] = f"1111111{n % 3}-1111-4111-8111-111111111111"  # three distinct sections
                item["productInfo"] = {"productUuid": "p" + item["uuid"]}
                n += 1
    _, api = make_api(default_handler({"getInStoreSearchV1": search, "getCatalogPresentationV2": catalog}))
    data = api.get("/store/items", params={"store": GROCERY_ID, "query": "frite", "address": ADDRESS, "limit": 50}).json()["data"]
    assert data["items"] and all(i.get("category") == "Aisle" for i in data["items"])
    assert modes[:2] == [True, False] and modes[2:] == [False, False]  # one wrong guess in total, not one per section


def test_no_aisle_lookup_when_fields_do_not_ask_for_it(make_api):
    search = fixture("instore_search")
    for sections in search["data"]["catalogSectionsMap"].values():
        for section in sections:
            section["payload"]["standardItemsPayload"]["title"] = None
            for item in section["payload"]["standardItemsPayload"]["catalogItems"]:
                item["productInfo"] = {"productUuid": "p" + item["uuid"]}
    client, api = make_api(default_handler({"getInStoreSearchV1": search}))
    api.get("/search/items", params={"query": "frite", "address": ADDRESS, "store_ids": GROCERY_ID, "fields": "name,price"})
    assert "getCatalogPresentationV2" not in client.rpcs()


def test_a_line_handed_out_twice_by_the_pool_never_poisons_the_picker(make_api):
    """Regression (2026-12-03 19:21 Paris): acquire() returned a line that was already active; after a refusal dropped it,
    a stale copy stayed listed without counters and every request failed with a KeyError until restart."""
    import asyncio
    lines = "http://u:p_session-AAAAAA@h:1,http://u:p_session-BBBBBB@h:1"
    client, _ = make_api(proxy=lines, proxy_always=True)
    first = client._pool.lines[0]
    client._pool.acquire = lambda: (first, 0.0)  # the pool keeps answering with the same line

    async def scenario():
        picked = [await client._pick() for _ in range(6)]  # concurrent users: inflight grows, a 2nd "new" line is requested
        client._drop_session(first)  # a refusal retires it
        again = [await client._pick() for _ in range(3)]
        return picked + again

    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(scenario())
    finally:
        loop.close()
    assert len(result) == 9 and client._active.count(first) <= 1


def test_the_service_keeps_answering_after_many_refusals(make_api):
    seen = []

    def handler(call):
        seen.append(call["line"])
        if len(seen) <= 40:
            return FakeResponse(403, b'{"status":"failure","metadata":{"botdefense":{"state":"challenge"}}}')
        return default_handler()(call)

    lines = ",".join(f"http://u:p_session-{c * 6}@h:1" for c in "ABCDEFGH")
    _, api = make_api(handler, proxy=lines, proxy_always=True)
    codes = [api.get("/address", params={"query": f"rue {n}"}).status_code for n in range(20)]
    assert set(codes) <= {200, 503}  # blocked answers are JSON 503, never a 500 internal error
    assert api.get("/address", params={"query": "rue finale"}).status_code in (200, 503)


def test_a_refused_fingerprint_is_avoided_and_sessions_rotate_over_the_others(make_api):
    client, _ = make_api(impersonate="firefox133,safari17_0")
    seen = {client._profile_for_new_session() for _ in range(6)}
    assert seen == {"firefox133", "safari17_0"}
    for _ in range(3):
        client._note_profile_refusal("firefox133")
    assert {client._profile_for_new_session() for _ in range(6)} == {"safari17_0"}
    assert client.health_status()["fingerprints"] == {"firefox133": "avoided", "safari17_0": "ok"}
    for _ in range(3):  # if every fingerprint is refused, sessions still open (no deadlock) with all of them
        client._note_profile_refusal("safari17_0")
    assert {client._profile_for_new_session() for _ in range(6)} == {"firefox133", "safari17_0"}


def test_single_fingerprint_config_is_never_marked_avoided(make_api):
    client, _ = make_api(impersonate="firefox133")
    for _ in range(5):
        client._note_profile_refusal("firefox133")
    assert client._profile_for_new_session() == "firefox133"
