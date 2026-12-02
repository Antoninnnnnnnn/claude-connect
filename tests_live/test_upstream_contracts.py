"""Contract canaries: assert real upstream responses still carry what we promise.

Each test names the upstream change it is meant to catch. A failure can mean
an outage, rejected authentication or a changed response. Read the assertion
and service status before changing the matching parser.
"""

import pytest

pytestmark = pytest.mark.live


# --------------------------------------------------------------------- health


@pytest.mark.parametrize("service", ["vinted", "leboncoin", "ecoledirecte", "lacentrale", "youtube", "ubereats"])
def test_health_is_up(http, bases, service):
    response = http.get(f"{bases[service]}/health")
    assert response.status_code == 200
    assert response.json()["ok"] is True


@pytest.mark.parametrize("service", ["vinted", "leboncoin", "ecoledirecte", "lacentrale", "youtube", "ubereats"])
def test_api_key_is_enforced(http, bases, service):
    path = {"ecoledirecte": "/status", "youtube": "/languages", "ubereats": "/categories"}.get(service, "/search")
    response = http.get(f"{bases[service]}{path}")
    assert response.status_code == 401, "protected endpoint answered without a key"
    assert response.json()["ok"] is False


# --------------------------------------------------------------------- Vinted


def test_vinted_search_still_parses(call):
    """Catches an unavailable catalog as well as renamed listing fields."""
    response = call("vinted", "/search", allow_errors=True, query="nike", per_page=5)
    assert response.status_code == 200, response.json().get("code")
    data = response.json()
    assert data["ok"] is True
    items = data["data"]["items"]
    assert items, "no items: search contract or session handling broke"
    first = items[0]
    for field in ("id", "title", "price", "url"):
        assert first.get(field) is not None, f"Vinted item lost `{field}`"
    assert first["url"].startswith("https://www.vinted.")


def test_vinted_brand_and_size_present_somewhere(call):
    """Brand and size are public catalog card fields."""
    items = call("vinted", "/search", query="nike", per_page=20).json()["data"]["items"]
    assert any(item.get("brand") for item in items), "no item carried a brand"
    assert any(item.get("size") for item in items), "no item carried a size"


def test_vinted_price_stats(call):
    data = call("vinted", "/price-stats", query="nike", per_page=30, include_comparables=True).json()["data"]
    assert data["count"] > 0
    assert data["min"] is not None and data["max"] is not None
    assert data["price_basis"] == "active_asking_prices"
    assert data["comparables"]


def test_vinted_item_from_catalog(call):
    found = call("vinted", "/search", query="nike", per_page=5).json()["data"]["items"]
    response = call("vinted", "/item", allow_errors=True, url=found[0]["url"])
    if response.status_code == 404:
        pytest.skip("Listing disappeared after the catalog was fetched")
    assert response.status_code == 200, response.json().get("code")
    data = response.json()["data"]
    assert data["source"] == "item_page"
    assert data["item"]["id"] == found[0]["id"]
    assert data["item"]["price"] is not None


# ------------------------------------------------------------------ Leboncoin


def test_leboncoin_search_still_parses(call):
    """Catches: /finder/search renaming list_id, subject or price_cents."""
    data = call(
        "leboncoin", "/search", text="nike", category="sneakers", limit=5
    ).json()
    assert data["ok"] is True
    items = data["data"]["items"]
    assert items, "no ads: payload building or DataDome handling broke"
    first = items[0]
    for field in ("id", "title", "price", "url"):
        assert first.get(field) is not None, f"Leboncoin ad lost `{field}`"
    assert first["url"].startswith("https://www.leboncoin.fr/")


def test_leboncoin_pagination_metadata(call):
    """`total` disappearing would silently break result-count reporting."""
    pagination = call("leboncoin", "/search", text="velo", limit=5).json()["data"]["pagination"]
    assert pagination["returned"] > 0
    assert pagination.get("total") is not None, "search lost its `total`"


def test_leboncoin_text_query_is_actually_applied(call):
    """Regression guard for the lbc percent-decoding bug.

    If `_sanitize_payload` stopped decoding, the API would search the literal
    string `velo+electrique` and return nothing.
    """
    data = call("leboncoin", "/search", text="velo electrique", limit=10).json()["data"]
    assert data["items"], "multi-word search returned nothing: check _sanitize_payload"


def test_leboncoin_paging_returns_different_ads(call):
    """Regression guard for the bogus `filters.enums.page` bug."""
    first = call("leboncoin", "/search", text="nike", limit=5, page=1).json()["data"]["items"]
    second = call("leboncoin", "/search", text="nike", limit=5, page=2).json()["data"]["items"]
    assert second, "page 2 was empty: the page filter may be mangled again"
    assert {item["id"] for item in first} != {item["id"] for item in second}


def test_leboncoin_category_filter_is_honoured(call):
    items = call("leboncoin", "/search", text="nike", category="sneakers", limit=10).json()["data"]["items"]
    assert items
    assert all(item.get("category_id") == "53" for item in items)


# ----------------------------------------------------------------- La Centrale


def test_centrale_search_still_parses(call):
    """Catches: recherche.lacentrale.fr v5 changing its hit shape."""
    data = call(
        "lacentrale", "/search", make="RENAULT", model="ZOE", limit=5
    ).json()
    assert data["ok"] is True
    items = data["data"]["items"]
    assert items, "no hits: upstream key, params or JSON shape changed"
    first = items[0]
    for field in ("id", "title", "make", "price", "url"):
        assert first.get(field) is not None, f"La Centrale hit lost `{field}`"


def test_centrale_listing_url_scheme_still_valid(call):
    """The detail URL encodes the ref letter as its ASCII code.

    If lacentrale.fr reverts that scheme, every link we hand out 404s.
    """
    import httpx

    items = call("lacentrale", "/search", make="RENAULT", model="ZOE", limit=1).json()["data"]["items"]
    url = items[0]["url"]
    with httpx.Client(timeout=45.0, follow_redirects=True) as session:
        response = session.head(url)
    assert response.status_code != 404, f"listing URL scheme broke: {url}"


def test_centrale_vehicle_block_present(call):
    data = call(
        "lacentrale", "/search", make="RENAULT", model="ZOE", limit=3, include_vehicle="true"
    ).json()["data"]
    assert any(item.get("vehicle") for item in data["items"]), "vehicle block vanished"


def test_centrale_ev_metadata_extraction_still_fires(call):
    """ZOE titles carry `22KWH` / `Q210`; losing this means the regexes went stale."""
    items = call("lacentrale", "/search", make="RENAULT", model="ZOE", limit=24).json()["data"]["items"]
    assert any(item.get("battery_capacity_kwh") for item in items), (
        "no ZOE reported a battery capacity: check extract_ev_metadata"
    )


def test_centrale_zip_distance_filter_is_accepted(call):
    """A rejected bucket value would come back as an upstream 4xx."""
    response = call(
        "lacentrale", "/search", make="RENAULT", zip="27000", distance_km=50, limit=3
    )
    assert response.status_code == 200


def test_centrale_price_stats(call):
    data = call("lacentrale", "/price-stats", make="RENAULT", model="ZOE", limit=30).json()["data"]
    assert data["priced_count"] > 0
    assert data["median"] is not None


def test_centrale_listing_detail(call):
    items = call("lacentrale", "/search", make="RENAULT", model="ZOE", limit=1).json()["data"]["items"]
    data = call("lacentrale", f"/listing/{items[0]['id']}").json()
    assert data["ok"] is True
    assert data["data"]["item"]["id"] == items[0]["id"]


def test_centrale_rejects_foreign_url(call):
    """SSRF guard on the `url` passthrough."""
    response = call(
        "lacentrale", "/search", allow_errors=True, url="https://evil.example/listing"
    )
    assert response.status_code in {422, 502}
    assert response.json()["ok"] is False


# ---------------------------------------------------------------- EcoleDirecte


def test_ecoledirecte_login_works(call, ecoledirecte_ready):
    """Catches: another APIVERSION bump or a new auth header requirement."""
    session = call("ecoledirecte", "/status").json()["data"]["session"]
    if not session["logged_in"]:
        pytest.fail(
            f"not logged in (last error: {session['last_error']}). "
            "An APIVERSION bump usually means upgrading the ecoledirecte package."
        )


def test_ecoledirecte_homework_decodes(call, ecoledirecte_ready):
    """Regression guard for the missing `base64` import."""
    data = call("ecoledirecte", "/homework").json()
    assert data["ok"] is True
    assert isinstance(data["data"], dict)
    assert not data.get("warnings"), "homework texts are only partially available"
    for entries in data["data"].values():
        for entry in entries:
            assert "subject" in entry
            if "content" in entry:
                assert "Erreur de décodage" not in entry["content"]


def test_ecoledirecte_schedule(call, ecoledirecte_ready):
    data = call("ecoledirecte", "/schedule").json()
    assert data["ok"] is True
    assert isinstance(data["data"], list)
    for lesson in data["data"]:
        assert lesson["subject"] and lesson["start"] and lesson["end"]


def test_ecoledirecte_grades(call, ecoledirecte_ready):
    data = call("ecoledirecte", "/grades").json()
    assert data["ok"] is True
    assert isinstance(data["data"]["notes"], list)
    assert isinstance(data["data"]["periodes"], list)
    for period in data["data"]["periodes"]:
        assert "is_annual" in period
        assert period["is_annual"] is None or isinstance(period["is_annual"], bool)
    for note in data["data"]["notes"]:
        assert "subject" in note and "grade" in note and "out_of" in note
        for field in ["subject_code", "parent_subject", "sub_subject_code", "period_code", "period_id", "non_significant"]:
            assert field in note, f"grade lost {field}"


def test_ecoledirecte_messages(call, ecoledirecte_ready):
    data = call("ecoledirecte", "/messages").json()
    assert data["ok"] is True
    assert isinstance(data["data"], list)
    for message in data["data"]:
        assert "subject" in message and "from" in message and "read" in message
        assert isinstance(message.get("id"), int) and message["id"] > 0


def test_ecoledirecte_already_read_message_body(call, ecoledirecte_ready):
    headers = call("ecoledirecte", "/messages").json()["data"]
    selected = next((m for m in headers if m.get("read") is True), None)
    if selected is None:
        pytest.skip("No already-read message available; do not mark an unread message for a canary")
    response = call("ecoledirecte", f"/messages/{selected['id']}")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["id"] == selected["id"]
    assert "content" in data and (data["content"] is None or isinstance(data["content"], str))


def test_ecoledirecte_past_homework_day(call, ecoledirecte_ready):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    day = (datetime.now(ZoneInfo("Europe/Paris")).date() - timedelta(days=2)).isoformat()
    response = call("ecoledirecte", "/homework", date=day)
    assert response.status_code == 200
    data = response.json()["data"]
    assert isinstance(data, dict) and set(data) <= {day}


def test_ecoledirecte_compact_schedule(call, ecoledirecte_ready):
    response = call("ecoledirecte", "/schedule", compact=True)
    assert response.status_code == 200
    for lesson in response.json()["data"]:
        assert not {"color", "subject_code", "has_homework", "has_content"}.intersection(lesson)
        assert "id" in lesson and "is_cancelled" in lesson


def test_ecoledirecte_rejects_invented_filters(call):
    response = call("ecoledirecte", "/homework", invented_filter="value")
    assert response.status_code == 422
    assert response.json()["error"] == "Unknown query parameters"


def test_ecoledirecte_archived_subjects_do_not_use_blank_names(call, ecoledirecte_ready):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo("Europe/Paris"))
    current_start = now.year if now.month >= 8 else now.year - 1
    year = f"{current_start - 1}-{current_start}"
    response = call("ecoledirecte", "/grades", annee_scolaire=year)
    assert response.status_code == 200
    for note in response.json()["data"]["notes"]:
        assert note.get("subject") != "" and note.get("parent_subject") != ""
        assert "subject_code" in note


def test_ecoledirecte_status_does_not_leak_credentials(call, api_key):
    """`last_error` embeds the upstream payload, which contains the login body."""
    import json as json_lib

    body = json_lib.dumps(call("ecoledirecte", "/status").json())
    assert "motdepasse" not in body or "[redacted]" in body


def test_ecoledirecte_health_hides_session_state(http, bases):
    """Public probe must not expose login state; /status is key-protected."""
    data = http.get(f"{bases['ecoledirecte']}/health").json()
    assert "session" not in data["data"]


# -------------------------------------------------------------------- YouTube


def test_youtube_transcript_still_parses(call):
    """Catches: YouTube changing the watch page or innertube player response that
    youtube-transcript-api scrapes. dQw4w9WgXcQ has carried a manual English track
    for years, so a miss here is a breakage, not a video change."""
    # A 502 also fails the availability check; inspect egress before the parser.
    body = call("youtube", "/transcript", video="dQw4w9WgXcQ", lang="en", strict="true", max_chars=2000).json()
    assert body["ok"] is True, body
    data = body["data"]
    assert data["language_code"] == "en" and data["is_generated"] is False
    assert data["text"].startswith("["), "timestamped paragraphs lost"
    assert "never gonna" in data["text"].lower()
    assert data["duration"] and data["duration"] > 150
    # videoDetails comes through the light path's field mask: a missing title means
    # YouTube stopped honouring the mask (the service still works via the fallback).
    assert data.get("title"), "title lost: check the X-Goog-FieldMask light path"


def test_youtube_languages_lists_tracks(call):
    data = call("youtube", "/languages", video="https://youtu.be/dQw4w9WgXcQ").json()
    codes = {track["code"] for track in data["data"]["languages"]}
    assert "en" in codes


def test_youtube_search_still_parses(call):
    """Catches: YouTube renaming or migrating search renderers (videoRenderer ->
    lockupViewModel is half done in 2026-09). The parser skips what it does not know,
    so a shape change shows up as no items or items missing fields, not as an error."""
    data = call("youtube", "/search", q="3blue1brown neural network", limit=25).json()["data"]
    videos = [item for item in data["items"] if item["type"] == "video"]
    assert len(videos) >= 5, data
    assert all(len(video["id"]) == 11 and video.get("title") for video in videos)
    assert sum(bool(video.get("duration")) for video in videos) >= len(videos) // 2, "durations lost"
    assert data["next"], "search continuation token lost"


def test_youtube_channel_tab_and_sort_still_parse(call):
    """Catches: the channel tab params, the sort chips, or the lockup layout changing."""
    data = call("youtube", "/channel", channel="@3blue1brown", limit=3).json()["data"]
    assert data["channel"]["id"] == "UCYO_jab_esuFRV4b17AJtAw"
    assert data["count"] == 3 and all(item.get("duration") for item in data["items"]), data
    popular = call("youtube", "/channel", channel="@3blue1brown", sort="popular", limit=1).json()["data"]
    # Its most viewed video has held the top spot for years.
    assert popular["items"][0]["id"] == "aircAruvnKk", popular


def test_youtube_video_metadata_still_parses(call):
    data = call("youtube", "/video", video="dQw4w9WgXcQ").json()["data"]
    assert data["published"].startswith("2009-10-2") and data["views"] > 1_000_000_000


# ------------------------------------------------------------------- Uber Eats

UBEREATS_ADDRESS = "Place de la République, Paris"


def test_ubereats_search_still_parses(call):
    """Catches: getSearchFeedV1 renaming store card fields (title, rating, ETA badges)
    or the address box (mapsSearchV1 + getDeliveryLocationV1) changing shape."""
    data = call("ubereats", "/search", query="pizza", address=UBEREATS_ADDRESS, limit=15).json()["data"]
    assert data["location"]["latitude"] and data["location"]["address"], data["location"]
    stores = data["stores"]
    assert len(stores) >= 5, data
    assert all(s["id"] and s["name"] and s["url"].startswith("https://www.ubereats.com/") for s in stores)
    assert sum(1 for s in stores if s.get("rating")) >= len(stores) // 2, "ratings lost"
    open_stores = [s for s in stores if s["is_open"]]
    assert all(s.get("eta_min") for s in open_stores), "delivery times lost on open stores"
    assert data.get("next_offset"), "search pagination lost"


def test_ubereats_stores_feed_is_a_plain_list(call):
    """Catches: getFeedV1 ignoring the explicit sort and sending the ~450 KB carousel feed again."""
    data = call("ubereats", "/stores", address=UBEREATS_ADDRESS, limit=40).json()["data"]
    assert data["count"] >= 20, data


def test_ubereats_store_menu_and_item_options(call):
    """Catches: getStoreV1 catalog sections or getMenuItemV1 customizations changing shape."""
    store = call("ubereats", "/search", query="McDonald's", address=UBEREATS_ADDRESS, limit=3).json()["data"]["stores"][0]
    details = call("ubereats", "/store", store=store["url"]).json()["data"]
    assert details["type"] == "restaurant" and details["address"] and details["item_count"] >= 30, details
    assert len(details["categories"]) >= 3 and details.get("hours")
    items = call("ubereats", "/store/items", store=store["id"], limit=80, include_description="false").json()["data"]["items"]
    assert items and all(i["price"] is not None for i in items[:20])
    with_options = next(i for i in items if i.get("has_options"))
    item = call("ubereats", "/store/item", store=store["id"], item=with_options["id"]).json()["data"]["item"]
    assert item["options"] and item["options"][0]["choices"], item


def test_ubereats_grocery_aisle_pages(call):
    """Catches: grocery aisles (store `aisles`) or getCatalogPresentationV2 pages changing."""
    stores = call("ubereats", "/search", query="carrefour", address=UBEREATS_ADDRESS, vertical="grocery", limit=10).json()["data"]["stores"]
    store = next(s for s in stores if "carrefour" in s["name"].lower())
    details = call("ubereats", "/store", store=store["id"]).json()["data"]
    assert details["type"] == "grocery" and len(details["aisles"]) >= 10, details
    aisle = next(a for a in details["aisles"] if "fruits" in a["name"].lower() or "boissons" in a["name"].lower())
    page = call("ubereats", "/store/items", store=store["id"], category=aisle["id"], limit=10).json()["data"]
    assert page["count"] >= 5 and all(i["price"] for i in page["items"]), page


def test_ubereats_dish_across_stores(call):
    """Catches: getInStoreSearchV1 changing (the fan-out of /search/items relies on it)."""
    data = call("ubereats", "/search/items", query="frites", address=UBEREATS_ADDRESS, stores=3).json()["data"]
    assert data["stores_searched"] >= 1 and data["count"] >= 1, data
