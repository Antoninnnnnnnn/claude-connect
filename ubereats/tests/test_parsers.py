import pytest

from app import parsers as P
from app import refs
from conftest import GROCERY_ID, RESTAURANT_ID, fixture


# ---- ids and links ---------------------------------------------------------------------------

def test_store_id_forms_convert_offline():
    link_id = refs.encode_uuid(RESTAURANT_ID)
    assert len(link_id) == 22 and refs.decode_uuid(link_id) == RESTAURANT_ID
    link = f"https://www.ubereats.com/fr/store/mcdonalds-paris-republique/{link_id}?diningMode=DELIVERY"
    assert refs.parse_store(link) == RESTAURANT_ID
    assert refs.parse_store(link_id) == RESTAURANT_ID
    assert refs.parse_store(RESTAURANT_ID.upper()) == RESTAURANT_ID
    assert refs.store_link(RESTAURANT_ID, "mcdonalds-paris-republique") == \
        f"https://www.ubereats.com/fr/store/mcdonalds-paris-republique/{link_id}"


@pytest.mark.parametrize("value", ["", "pizza", "https://www.deliveroo.fr/store/x/abc", "https://www.ubereats.com/fr/city/paris"])
def test_bad_store_refs_are_refused(value):
    with pytest.raises(refs.RefError):
        refs.parse_store(value)


def test_item_link_carries_store_and_path():
    store_url = refs.store_link(RESTAURANT_ID, "mcdo")
    section, subsection, item = ("39120d29-b93c-50d8-912f-076457c6cb3b", "4c800169-d55c-5f8c-9445-425832f66d30",
                                 "dcf83c16-dc6b-5b72-8b0f-96472850f806")
    parsed = refs.parse_item(refs.item_link(store_url, section, subsection, item))
    assert parsed == {"item": item, "store": RESTAURANT_ID, "section": section, "subsection": subsection}
    assert refs.parse_item(item)["store"] is None


def test_latlng_versus_text_address():
    assert refs.parse_latlng("48.8676, 2.3640") == (48.8676, 2.364)
    assert refs.parse_latlng("10 rue de Rivoli, Paris") is None
    with pytest.raises(refs.RefError):
        refs.parse_latlng("95.0,2.0")


# ---- values --------------------------------------------------------------------------------------

def test_french_numbers_and_counts():
    assert P.to_float("2,49 €") == 2.49
    assert P.to_float("€3.00") == 3.0
    assert P.to_float("25,8 km") == 25.8
    assert P.parse_count("10,000+") == 10000
    assert P.money(1390) == 13.9 and P.money(None) is None
    assert P.fold("Crème Brûlée") == "creme brulee"


def test_opening_spans_are_merged_across_menus_and_midnight():
    # McDonald's: one span per menu (DÉJEUNER & DINER, McCAFÉ...), some running past midnight.
    assert P.merge_spans([(151, 284), (285, 540), (615, 150), (360, 540), (615, 1320)]) == ["02:31-09:00", "10:15-02:30"]
    # Supermarket: 09:00-23:59 then 00:00-03:00 is one evening.
    assert P.merge_spans([(540, 1439), (0, 180)]) == ["09:00-03:00"]


# ---- store cards -----------------------------------------------------------------------------------

def test_search_cards_report_open_closed_and_too_far():
    cards = P.feed_cards(fixture("search_feed")["data"])
    open_card, closed, far = cards
    assert open_card["is_open"] is True and open_card["eta_min"] and open_card["eta_max"] >= open_card["eta_min"]
    assert open_card["offers"] and open_card["url"].startswith("https://www.ubereats.com/fr/store/")
    assert isinstance(open_card["rating"], float) and open_card["review_count"] > 0
    assert closed["is_open"] is False and closed["eta_min"] is None and "Fermé" in closed["status"]
    assert far["too_far"] is True and far["distance_km"] > 20


def test_feed_cards_skip_duplicates():
    feed = fixture("stores_feed")["data"]
    feed["feedItems"] = feed["feedItems"] + feed["feedItems"]
    assert len(P.feed_cards(feed)) == 2


# ---- store bundles ---------------------------------------------------------------------------------

def test_restaurant_bundle_keeps_real_categories_and_unique_items():
    raw = fixture("store_restaurant")["data"]
    sections = next(iter(raw["catalogSectionsMap"].values()))
    shelf = next(s for s in sections if s["type"] == "HORIZONTAL_GRID")["payload"]["standardItemsPayload"]["catalogItems"]
    fries = next(s for s in sections if "FRITES" in s["payload"]["standardItemsPayload"]["title"]["text"])
    repeated = dict(fries["payload"]["standardItemsPayload"]["catalogItems"][0])
    shelf.append(repeated)  # the featured shelf repeats a dish of a real category, as on the live site
    bundle = P.store_bundle(raw)
    details = bundle["details"]
    assert details["name"].startswith("McDonald's") and details["type"] == "restaurant" and details["chain"] == "McDonald's"
    assert details["postal_code"] == "75003" and details["phone"].startswith("+33")
    assert bundle["is_grocery"] is False
    names = [c["name"] for c in bundle["categories"]]
    assert names[-1] == "Articles en vedette"  # leftovers of the featured shelf come after the real categories
    featured = bundle["categories"][-1]
    assert repeated["uuid"] not in featured["_items"] and len(featured["_items"]) == len(shelf) - 1
    ids = [i for c in bundle["categories"] for i in c["_items"]]
    assert len(ids) == len(set(ids)) and set(ids) == set(bundle["items"])
    assert bundle["items"][repeated["uuid"]]["category"] == fries["payload"]["standardItemsPayload"]["title"]["text"]
    item = next(iter(bundle["items"].values()))
    assert item["price"] > 0 and item["_section"] and item["_subsection"]


def test_store_notice_keeps_time_but_not_proxy_range():
    raw = fixture("store_restaurant")["data"]
    raw["storeInfoMetadata"]["storeAvailablityStatus"] = {"state": "TOO_FAR_TO_DELIVER", "displayMessage": "Trop loin pour livrer"}
    far = P.store_bundle(raw)["details"]
    assert far["notice"] is None and far["is_open"] is True  # judged from the proxy IP, not the user's address
    raw["storeInfoMetadata"]["storeAvailablityStatus"] = {"state": "STORE_CLOSING_SOON", "displayMessage": "Ferme dans 3 min."}
    assert P.store_bundle(raw)["details"]["notice"] == "Ferme dans 3 min."
    raw["storeInfoMetadata"]["storeAvailablityStatus"] = {"state": "STORE_CLOSED", "displayMessage": "Fermé"}
    assert P.store_bundle(raw)["details"]["is_open"] is False


def test_grocery_bundle_lists_aisles_not_menus():
    bundle = P.store_bundle(fixture("store_grocery")["data"])
    assert bundle["is_grocery"] is True and bundle["details"]["type"] == "grocery"
    assert bundle["details"]["menus"] is None
    names = [a["name"] for a in bundle["aisles"]]
    assert "Laitage et Produits Frais" in names or len(names) >= 10
    assert all(a["id"] for a in bundle["aisles"])
    assert bundle["items"]  # storefront shelves


def test_catalog_page_groups_and_subcategories():
    data = fixture("catalog_aisle")["data"]
    groups = P.catalog_groups(data["catalog"])
    assert groups and all(g["items"] for g in groups)
    assert any(not g["featured"] for g in groups)
    subs = P.subcategories(data)
    assert {"Beurres et margarines", "Lait"} <= {s["name"] for s in subs}


def test_item_details_nest_choices_with_extra_prices():
    details = P.item_details(fixture("menu_item")["data"])
    assert details["name"] == "BIG MAC™" and details["price"] == 13.9
    group = details["options"][0]
    assert group["required"] is True and group["min"] == 1 and group["max"] == 1
    maxi = next(c for c in group["choices"] if "MAXI" in c["name"])
    assert maxi["extra_price"] == 1.6
    best_of = next(c for c in group["choices"] if c is not maxi)
    assert best_of["extra_price"] is None  # free choice: no 0 noise
    assert {sub["name"] for sub in maxi["options"]} >= {"ACCOMPAGNEMENT", "BOISSON"}
    assert details["disclaimer"]


def test_search_box_parsers():
    popular = P.popular(fixture("search_home")["data"])
    assert {"name": "Pizzas", "query": "Pizzas"} in popular["categories"]  # Uber's French title, not the English term
    assert "lait" in popular["frequent_searches"]["grocery"]
    rows = P.suggestions(fixture("suggestions")["data"])
    assert rows[0]["type"] == "store" and rows[0]["url"]
    assert {"type": "query", "text": "sushi"} in rows
    assert all(r["type"] in ("store", "query") for r in rows)


def test_grocery_store_uuid_matches_fixture():
    assert fixture("store_grocery")["data"]["uuid"] == GROCERY_ID
