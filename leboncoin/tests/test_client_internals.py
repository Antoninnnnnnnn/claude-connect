"""Cache, proxy rotation and the throttle/cache lock separation."""

import threading
import time

from app.config import Settings
from app.lbc_client import LeboncoinClient


# ------------------------------------------------------------------- json cache


def test_cache_roundtrip(client):
    client._store_json("k", {"v": 1})
    assert client._cached_json("k") == {"v": 1}


def test_cache_miss_is_none(client):
    assert client._cached_json("absent") is None


def test_cache_expires(settings):
    settings.lbc_cache_ttl = 0.05
    client = LeboncoinClient(settings)
    client._store_json("k", {"v": 1})
    time.sleep(0.08)
    assert client._cached_json("k") is None


def test_expired_entry_is_evicted_on_read(settings):
    settings.lbc_cache_ttl = 0.05
    client = LeboncoinClient(settings)
    client._store_json("k", {"v": 1})
    time.sleep(0.08)
    client._cached_json("k")
    assert "k" not in client._next_data_cache


def test_cache_disabled_by_zero_ttl(settings):
    settings.lbc_cache_ttl = 0
    client = LeboncoinClient(settings)
    client._store_json("k", {"v": 1})
    assert client._cached_json("k") is None


def test_cache_evicts_oldest_beyond_max_entries(client):
    """conftest pins max_entries to 3."""
    for index in range(3):
        client._store_json(f"k{index}", {"v": index})
        time.sleep(0.01)  # distinct timestamps so "oldest" is unambiguous
    client._store_json("k3", {"v": 3})
    assert len(client._next_data_cache) <= 3
    assert client._cached_json("k0") is None, "oldest entry should have been dropped"
    assert client._cached_json("k3") == {"v": 3}


# ---------------------------------------------------------------- proxy pool


def make_client(**overrides) -> LeboncoinClient:
    base = dict(_env_file=None, API_KEY="k", LBC_MIN_INTERVAL=0, LBC_PROXY_LINE_GAP=0)
    base.update(overrides)
    return LeboncoinClient(Settings(**base))


def test_no_proxy_configured_stays_direct_even_after_403():
    client = make_client()
    assert client.settings.proxy_urls() == []
    client._enter_proxy_mode()
    assert client._pick_proxy(0) is None


def test_proxy_unused_until_a_403():
    client = make_client(LBC_PROXIES="http://p1")
    assert client._pick_proxy(0) is None


def test_403_switches_to_proxy_then_back_after_cooldown():
    client = make_client(LBC_PROXIES="http://p1", LBC_PROXY_COOLDOWN=600)
    client._enter_proxy_mode()
    assert client._pick_proxy(0) == "http://p1"
    client._proxy_until = 0.0  # cooldown elapsed
    assert client._pick_proxy(0) is None


def test_proxy_mode_rotates_through_pool():
    client = make_client(LBC_PROXIES="http://p1,http://p2,http://p3")
    client._enter_proxy_mode()
    picks = [client._pick_proxy(0) for _ in range(4)]
    assert sorted(picks[:3]) == ["http://p1", "http://p2", "http://p3"], "every line used before any reuse"
    assert picks[3] == picks[0], "then the least recently used again"


def test_unknown_category_and_bad_location_are_invalid_not_internal():
    import pytest
    from app.lbc_client import LeboncoinInvalid
    client = make_client()
    with pytest.raises(LeboncoinInvalid):
        client._category_id("zzz-nope")
    with pytest.raises(LeboncoinInvalid):
        client._location_value(location="dept:abc", lat=None, lng=None, radius=None)
    with pytest.raises(LeboncoinInvalid):
        client._location_value(location="atlantis", lat=None, lng=None, radius=None)


def test_proxy_list_accepts_newline_and_semicolon_separators():
    client = make_client(LBC_PROXIES="http://p1;http://p2\nhttp://p3")
    assert client.settings.proxy_urls() == ["http://p1", "http://p2", "http://p3"]


def test_blank_proxy_env_becomes_none():
    assert make_client(LBC_PROXY="   ").settings.lbc_proxy is None


def test_duplicate_proxies_are_deduplicated():
    client = make_client(LBC_PROXIES="http://p1", LBC_PROXY="http://p1")
    assert client.settings.proxy_urls() == ["http://p1"]


# ------------------------------------------------- throttle / cache lock split


def test_throttle_does_not_block_cache_reads():
    """Regression: pacing used to sleep while holding the cache lock.

    A cache hit had to wait out another request's throttle interval. Pacing and
    state now use separate locks, so a read stays fast under a running throttle.
    """
    client = make_client(LBC_MIN_INTERVAL=1.0)
    client._store_json("warm", {"v": 1})
    client._throttle()  # arm the interval so the next call has to sleep

    throttling = threading.Thread(target=client._throttle, daemon=True)
    throttling.start()
    time.sleep(0.05)  # ensure the thread is inside its sleep

    started = time.monotonic()
    assert client._cached_json("warm") == {"v": 1}
    elapsed = time.monotonic() - started

    assert elapsed < 0.3, f"cache read blocked for {elapsed:.2f}s behind the throttle"
    throttling.join(timeout=3)


def test_throttle_still_paces_sequential_calls():
    """The separation must not weaken the rate limit itself."""
    client = make_client(LBC_MIN_INTERVAL=0.3)
    client._throttle()
    started = time.monotonic()
    client._throttle()
    assert time.monotonic() - started >= 0.25


def test_throttle_serialises_concurrent_callers():
    client = make_client(LBC_MIN_INTERVAL=0.2)
    started = time.monotonic()
    threads = [threading.Thread(target=client._throttle) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=5)
    # Three calls at 0.2s spacing cannot all finish instantly.
    assert time.monotonic() - started >= 0.3


# -------------------------------------------------------------------- shutdown


def test_close_clears_cache_and_session(client):
    client._store_json("k", {"v": 1})
    client.close()
    assert client._next_data_cache == {}
    assert client._sessions == {}


def test_search_pages_do_not_overlap_when_limit_spans_several_upstream_pages():
    client = make_client()
    seen: list[int] = []

    def fake_fetch(url, page_number, page_size):
        seen.append(page_number)
        return {"ads": [], "total": 0, "max_pages": 10}

    client._fetch_search_json = fake_fetch
    for page in (1, 2, 3):
        try:
            client.search(text="x", limit=105, page=page)
        except Exception:
            pass
    assert seen == [1, 2, 3, 4, 5, 6, 7, 8, 9]


def test_request_max_pages_uses_the_api_limit_not_upstream_pages():
    assert LeboncoinClient._request_max_pages(16, 3) == 6
    assert LeboncoinClient._request_max_pages(16, 1) == 16
    assert LeboncoinClient._request_max_pages(None, 3) is None


def test_strip_datadome_removes_only_that_cookie():
    from curl_cffi import requests as curl_requests

    session = curl_requests.Session()
    session.cookies.set("datadome", "abc", domain="api.leboncoin.fr")
    session.cookies.set("other", "keep", domain="api.leboncoin.fr")
    client = make_client()
    client._strip_datadome(session)
    assert session.cookies.get("datadome") is None
    assert session.cookies.get("other") == "keep"
    assert client._datadome_saved[None][0] == "abc", "kept aside for the ad endpoint"


def test_delivery_fees_are_exposed_and_total_uses_cheapest_option():
    client = make_client()
    ad = {
        "list_id": 1,
        "subject": "x",
        "price_cents": 10000,
        "buyer_fee": {"amount": 199},
        "shipping_fees": [
            {"shipping_type": "colissimo", "price": 929},
            {"shipping_type": "mondial_relay", "price": 399},
        ],
        "attributes": [{"key": "shippable", "value": "true"}],
    }
    item = client._normalize_ad(
        ad, include_image=False, include_images=False, include_body=False, include_owner=False,
        include_attributes=False, include_coordinates=False, include_raw=False,
    ).model_dump(exclude_none=True)
    assert item["buyer_fee"] == 1.99
    assert item["final_price"] == 105.98  # 100 + 1.99 + 3.99
    assert item["shipping"]["fees"] == [
        {"method": "colissimo", "price": 9.29},
        {"method": "mondial_relay", "price": 3.99},
    ]


def test_no_delivery_total_without_shipping_fees():
    client = make_client()
    item = client._normalize_ad(
        {"list_id": 2, "subject": "y", "price_cents": 5000, "buyer_fee": {"amount": 130}},
        include_image=False, include_images=False, include_body=False, include_owner=False,
        include_attributes=False, include_coordinates=False, include_raw=False,
    ).model_dump(exclude_none=True)
    assert item["buyer_fee"] == 1.3
    assert "final_price" not in item


def test_final_price_for_in_person_only_ad_is_the_bare_price():
    client = make_client()
    price, note = client._final_price_info({"price_cents": 4000}, ["face_to_face"])
    assert price == 40.0 and "main propre" in note
    assert client._final_price_info({"price_cents": 4000}, ["mondial_relay", "face_to_face"]) == (None, None)


def test_proxy_always_never_goes_direct_and_keeps_one_session_per_line():
    client = make_client(LBC_PROXIES="http://p1,http://p2", LBC_PROXY_ALWAYS=True)
    first, second = client._pick_proxy(0), client._pick_proxy(1)
    assert {first, second} == {"http://p1", "http://p2"}, "requests spread over the IPs, never direct"
    session = client._acquire_session(first)
    assert client._acquire_session(first) is session, "each line keeps its own warm session"
    assert client._acquire_session(second) is not session, "cookies never shared between IPs"


def test_403_rests_the_line_and_moves_to_the_next():
    client = make_client(LBC_PROXIES="http://p1,http://p2", LBC_PROXY_ALWAYS=True)
    client._rest_line("http://p1", "HTTP 403")
    assert {client._pick_proxy(i) for i in range(3)} == {"http://p2"}
    assert client.traffic()["line_switches"] == 1


def test_per_ip_pacing_waits_instead_of_reusing_an_ip_too_soon(monkeypatch):
    import app.lbc_client as module

    slept = []
    monkeypatch.setattr(module.time, "sleep", lambda s: slept.append(s))
    client = make_client(LBC_PROXIES="http://p1", LBC_PROXY_ALWAYS=True, LBC_PROXY_LINE_GAP=20, LBC_PROXY_MAX_WAIT=60)
    client._pick_proxy(0)
    client._pick_proxy(1)
    assert slept and 19 < slept[-1] <= 20


def test_pool_file_takes_precedence(tmp_path):
    f = tmp_path / "pool.txt"
    f.write_text("http://gw:1000:user:pw_session-AAA\nhttp://gw:1000:user:pw_session-BBB\n")
    client = make_client(LBC_PROXIES="http://other", LBC_PROXY_FILE=str(f))
    assert client.settings.proxy_urls() == ["http://user:pw_session-AAA@gw:1000", "http://user:pw_session-BBB@gw:1000"]
    assert client.pool_stats()["lines"] == 2


def test_single_rotating_line_is_reused_on_a_new_connection_when_resting():
    client = make_client(LBC_PROXIES="http://gw", LBC_PROXY_ALWAYS=True)
    client._rest_line("http://gw", "HTTP 429")
    assert client._pick_proxy(0) == "http://gw"


def test_gone_ad_is_never_requested_again():
    import pytest
    from app.lbc_client import LeboncoinNotFound

    client = make_client()
    calls = []

    def fake_request(method, url, payload=None, needs_cookie=False):
        calls.append(url)
        raise LeboncoinNotFound("Leboncoin resource not found")

    client._request_json = fake_request
    for _ in range(2):
        with pytest.raises(LeboncoinNotFound):
            client._fetch_ad_json("42")
    assert len(calls) == 1


def test_ad_is_cached_per_id():
    client = make_client()
    calls = []
    client._request_json = lambda *a, **k: calls.append(1) or {"list_id": 7}
    client._fetch_ad_json("7")
    client._fetch_ad_json("7")
    assert len(calls) == 1


def test_saved_datadome_cookie_replaces_the_priming_request():
    from curl_cffi import requests as curl_requests

    client = make_client()
    client._datadome_saved = {None: ("tok", "api.leboncoin.fr", "/")}
    session = curl_requests.Session()
    session.post = lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not prime"))
    client._prime_session(session)
    assert session.cookies.get("datadome") == "tok"


def test_url_param_rejects_pages_that_are_not_a_search_url():
    import pytest
    from app.lbc_client import LeboncoinInvalid

    client = make_client()
    good = client._build_search_url(text=None, category=None, location=None, lat=None, lng=None, radius=None,
                                    price_min=None, price_max=None, sort="newest", page=2,
                                    url="https://www.leboncoin.fr/recherche?text=ecran&price=10-60")
    assert "text=ecran" in good and "page=2" in good
    for bad in ("https://www.leboncoin.fr/cl/informatique/offres?text=moniteur",
                "https://www.leboncoin.fr/c/ordinateurs?text=moniteur", "https://example.com/recherche?text=x"):
        with pytest.raises(LeboncoinInvalid):
            client._build_search_url(text=None, category=None, location=None, lat=None, lng=None, radius=None,
                                     price_min=None, price_max=None, sort="newest", page=1, url=bad)


def test_proxy_error_rests_the_line_so_the_retry_takes_another_ip(monkeypatch):
    client = make_client(LBC_PROXIES="http://p1,http://p2", LBC_PROXY_ALWAYS=True, LBC_MAX_RETRIES=2)
    used = []

    class Boom:
        def request(self, *a, **k):
            raise ConnectionError("CONNECT tunnel failed, response 503")

        cookies = type("C", (), {"jar": [], "get": staticmethod(lambda *_: None)})()
        headers = {}
        def close(self): pass

    class Ok:
        status_code = 200
        headers = {"content-encoding": "zstd"}
        download_size = 10
        def json(self): return {"ok": True}

    class Good(Boom):
        def request(self, *a, **k):
            return Ok()

    def new_session(proxy):
        used.append(proxy)
        return Boom() if len(used) == 1 else Good()

    client._new_session = new_session
    monkeypatch.setattr("app.lbc_client.time.sleep", lambda *_: None)
    assert client._request_json("GET", "https://api.leboncoin.fr/x") == {"ok": True}
    assert used[0] != used[1]
    assert client.pool_stats()["resting"] == 1
