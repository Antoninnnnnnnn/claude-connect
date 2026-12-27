"""Tests for line_label fix, proxy DNS cache, in-flight dedupe, hedging, warm-on-start,
batch /ads, enriched search filters, enriched PriceStats, rate limit, and /mcp connector."""

import json
import socket
import threading
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.lbc_client import LeboncoinClient, LeboncoinError, LeboncoinInvalid, LeboncoinNotFound
from app.main import create_app
from app.proxy_pool import line_label


def make_settings(**overrides) -> Settings:
    base = dict(
        _env_file=None,
        API_KEY="api-secret",
        LBC_CONNECTOR_KEY="mcp-secret",
        LBC_PROXIES="",
        LBC_PROXY=None,
        DECODO_PROXY=None,
        DATAIMPULSE_PROXY=None,
        EVOMI_PROXY=None,
        VINTED_PROXY=None,
        LBC_MIN_INTERVAL=0,
        LBC_PROXY_LINE_GAP=0,
        LBC_CACHE_TTL=60,
        LBC_AD_CACHE_TTL=60,
        LBC_HEDGE_AFTER=0,
    )
    base.update(overrides)
    return Settings(**base)


def params_of(url: str) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}


# ------------------------------------------------------------------ 1. line_label


@pytest.mark.parametrize(
    ("proxy_url", "expected"),
    [
        ("http://user-session-6k7yab-time-30:pass@gw.example:1000", "session-6k7yab"),
        ("http://user-session-9z1x2c-time-30:pw@gw.example:1000", "session-9z1x2c"),
        ("http://u:pw_country-FR_session-abc123_ttl-30@gw:1000", "session-abc123"),
        ("http://u:secret_session-XQ65GDM4R@h:1", "session-5GDM4R"),
        ("http://u:pw_session--time-30@gw:1000", "gw:1000"),
        ("http://u:secret@gw.example:1000", "gw.example:1000"),
        (None, "direct"),
    ],
)
def test_line_label_extracts_session_token_cleanly(proxy_url, expected):
    assert line_label(proxy_url) == expected


# --------------------------------------------------------------- 2. DNS cache


def test_proxy_dns_cache_resolves_once_and_preserves_credentials(monkeypatch):
    calls = []

    def fake_getaddrinfo(host, port, family=0, type=0):
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.42", 0))]

    monkeypatch.setattr("app.lbc_client.socket.getaddrinfo", fake_getaddrinfo)
    client = LeboncoinClient(make_settings(LBC_PROXY_DNS_TTL=60))

    raw = "http://user-session-6k7yab-time-30:secret@proxy.vendor.test:8080"
    r1 = client._resolve_proxy(raw)
    r2 = client._resolve_proxy(raw)

    assert r1 == "http://user-session-6k7yab-time-30:secret@203.0.113.42:8080"
    assert r2 == r1
    assert calls == ["proxy.vendor.test"]
    assert client.cache_stats()["dns_entries"] == 1


def test_proxy_dns_cache_expires_and_skips_ip_literals(monkeypatch):
    calls = []

    def fake_getaddrinfo(host, port, family=0, type=0):
        calls.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.51.100.7", 0))]

    monkeypatch.setattr("app.lbc_client.socket.getaddrinfo", fake_getaddrinfo)
    client = LeboncoinClient(make_settings(LBC_PROXY_DNS_TTL=0.05))

    # IP literal never hits DNS
    assert client._resolve_proxy("http://u:p@192.0.2.1:9000") == "http://u:p@192.0.2.1:9000"
    assert calls == []

    # Hostname resolves, then expires
    client._resolve_proxy("http://u:p@gw.test:9000")
    time.sleep(0.07)
    client._resolve_proxy("http://u:p@gw.test:9000")
    assert len(calls) == 2


def test_proxy_dns_cache_falls_back_on_error_and_respects_zero_ttl(monkeypatch):
    calls = []

    def boom(host, port, family=0, type=0):
        calls.append(host)
        raise socket.gaierror("DNS unreachable")

    monkeypatch.setattr("app.lbc_client.socket.getaddrinfo", boom)
    client = LeboncoinClient(make_settings(LBC_PROXY_DNS_TTL=60))
    raw = "http://u:p@bad.test:8080"
    assert client._resolve_proxy(raw) == raw
    assert len(calls) == 1

    disabled = LeboncoinClient(make_settings(LBC_PROXY_DNS_TTL=0))
    assert disabled._resolve_proxy(raw) == raw
    assert len(calls) == 1


# ------------------------------------------------------- 3. In-flight dedupe


def test_inflight_dedupe_search_shares_single_upstream_request(monkeypatch):
    client = LeboncoinClient(make_settings(LBC_CACHE_TTL=0))
    upstream_calls = 0
    started = threading.Event()
    release = threading.Event()

    def slow_api(method, url, **kwargs):
        nonlocal upstream_calls
        upstream_calls += 1
        started.set()
        release.wait(timeout=5)
        return {"total": 2, "max_pages": 1, "ads": [{"list_id": 1, "subject": "A"}, {"list_id": 2, "subject": "B"}]}

    monkeypatch.setattr(client, "_request_json", slow_api)
    results = []
    errors = []

    def worker():
        try:
            results.append(client._fetch_search_json("https://www.leboncoin.fr/recherche?text=velo", 1, 20))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    assert started.wait(timeout=2)
    time.sleep(0.05)  # let followers block on the in-flight event
    release.set()
    for t in threads:
        t.join(timeout=5)

    assert not errors
    assert len(results) == 4
    assert upstream_calls == 1
    assert client.traffic()["deduped"] >= 1


def test_inflight_dedupe_ad_shares_request_and_propagates_errors(monkeypatch):
    client = LeboncoinClient(make_settings(LBC_AD_CACHE_TTL=0))
    calls = 0
    started = threading.Event()
    release = threading.Event()

    def slow_ad(method, url, **kwargs):
        nonlocal calls
        calls += 1
        started.set()
        release.wait(timeout=5)
        if calls == 1:
            return {"list_id": 55, "subject": "Camera"}
        raise LeboncoinNotFound("gone")

    monkeypatch.setattr(client, "_request_json", slow_ad)
    out = []
    threads = [threading.Thread(target=lambda: out.append(client._fetch_ad_json("55"))) for _ in range(3)]
    for t in threads:
        t.start()
    assert started.wait(timeout=2)
    time.sleep(0.05)
    release.set()
    for t in threads:
        t.join(timeout=5)

    assert calls == 1
    assert [r["list_id"] for r in out] == [55, 55, 55]

    # Error propagation & cleanup
    started.clear()
    release.clear()
    errs = []

    def worker_err():
        try:
            client._fetch_ad_json("99")
        except LeboncoinNotFound as exc:
            errs.append(exc)

    t1 = threading.Thread(target=worker_err)
    t2 = threading.Thread(target=worker_err)
    t1.start()
    t2.start()
    assert started.wait(timeout=2)
    time.sleep(0.05)
    release.set()
    t1.join(timeout=5)
    t2.join(timeout=5)
    assert len(errs) == 2
    assert calls == 2
    assert client._inflight == {}


# --------------------------------------------------------------- 4. Hedging


def test_hedged_fetch_races_slow_exit_and_returns_fast_second_leg(monkeypatch):
    client = LeboncoinClient(
        make_settings(
            LBC_PROXIES="http://u:p@192.0.2.1:8001,http://u:p@192.0.2.2:8002",
            LBC_PROXY_ALWAYS=True,
            LBC_HEDGE_AFTER=0.05,
        )
    )
    call_num = 0
    call_lock = threading.Lock()
    slow_release = threading.Event()

    def fake_fetch(url):
        nonlocal call_num
        with call_lock:
            call_num += 1
            idx = call_num
        if idx == 1:
            slow_release.wait(timeout=2.0)
            return {"props": {"pageProps": {"ad": {"list_id": 1, "subject": "Slow"}}}}
        return {"props": {"pageProps": {"ad": {"list_id": 1, "subject": "Fast"}}}}

    monkeypatch.setattr(client, "_fetch_next_data", fake_fetch)

    t0 = time.monotonic()
    data = client._hedged_fetch_next_data("https://www.leboncoin.fr/ad/collection/1")
    elapsed = time.monotonic() - t0
    slow_release.set()

    assert data["props"]["pageProps"]["ad"]["subject"] == "Fast"
    assert elapsed < 0.5, f"should return fast leg immediately, took {elapsed:.2f}s"
    assert client.traffic()["hedged"] == 1


def test_hedged_fetch_does_not_trigger_when_fast_or_disabled(monkeypatch):
    client = LeboncoinClient(
        make_settings(
            LBC_PROXIES="http://u:p@192.0.2.1:8001,http://u:p@192.0.2.2:8002",
            LBC_PROXY_ALWAYS=True,
            LBC_HEDGE_AFTER=1.0,
        )
    )
    calls = 0

    def fast_fetch(url):
        nonlocal calls
        calls += 1
        return {"props": {"pageProps": {"ad": {"list_id": 1}}}}

    monkeypatch.setattr(client, "_fetch_next_data", fast_fetch)
    res = client._hedged_fetch_next_data("https://www.leboncoin.fr/ad/collection/1")
    assert res["props"]["pageProps"]["ad"]["list_id"] == 1
    assert calls == 1
    assert client.traffic()["hedged"] == 0


def test_hedged_fetch_falls_back_to_second_leg_when_first_errors(monkeypatch):
    client = LeboncoinClient(
        make_settings(
            LBC_PROXIES="http://u:p@192.0.2.1:8001,http://u:p@192.0.2.2:8002",
            LBC_PROXY_ALWAYS=True,
            LBC_HEDGE_AFTER=0.05,
        )
    )
    n = 0
    lock = threading.Lock()

    def flaky_fetch(url):
        nonlocal n
        with lock:
            n += 1
            idx = n
        if idx == 1:
            time.sleep(0.08)
            raise LeboncoinError("exit 1 died")
        time.sleep(0.08)
        return {"props": {"pageProps": {"ad": {"list_id": 2, "subject": "Recovered"}}}}

    monkeypatch.setattr(client, "_fetch_next_data", flaky_fetch)
    res = client._hedged_fetch_next_data("https://www.leboncoin.fr/ad/collection/2")
    assert res["props"]["pageProps"]["ad"]["subject"] == "Recovered"
    assert client.traffic()["hedged"] == 1


# ----------------------------------------------------------- 5. Warm on start


def test_warm_on_start_runs_in_background_when_enabled(monkeypatch):
    called = threading.Event()
    settings = make_settings(LBC_WARM_ON_START=True)
    client = LeboncoinClient(settings)

    def fake_warm():
        called.set()
        return True

    monkeypatch.setattr(client, "warm", fake_warm)
    app = create_app(settings, client)
    with TestClient(app) as tc:
        assert tc.get("/health").status_code == 200
        assert called.wait(timeout=2.0)


def test_warm_method_handles_success_and_failure(monkeypatch):
    client = LeboncoinClient(make_settings())
    monkeypatch.setattr(client, "_fetch_next_data", lambda url: {"buildId": "b42"})
    assert client.warm() is True

    monkeypatch.setattr(client, "_fetch_next_data", lambda url: (_ for _ in ()).throw(LeboncoinError("down")))
    assert client.warm() is False


# ---------------------------------------------------------- 6. Batch GET /ads


def test_batch_ads_preserves_order_and_collects_errors(monkeypatch):
    settings = make_settings()
    client = LeboncoinClient(settings)

    def fake_fetch_ad(ad_id, *, include_body=True):
        if ad_id == "101":
            time.sleep(0.04)  # slower than 103 to prove order preservation
            return {"list_id": 101, "subject": "First", "price_cents": 1000}
        if ad_id == "102":
            raise LeboncoinNotFound("Leboncoin resource not found")
        if ad_id == "103":
            return {"list_id": 103, "subject": "Third", "price_cents": 3000}
        raise LeboncoinError("unexpected")

    monkeypatch.setattr(client, "_fetch_ad_json", fake_fetch_ad)

    app = create_app(settings, client)
    with TestClient(app, headers={"X-API-Key": "api-secret"}) as tc:
        resp = tc.get("/ads", params={"ids": "101,102,103,101"})
        assert resp.status_code == 200
        body = resp.json()
        assert body["ok"] is True
        assert [item["id"] for item in body["data"]["items"]] == [101, 103]
        assert list(body["data"]["errors"].keys()) == ["102"]

        # > 20 IDs -> 422
        too_many = ",".join(str(i) for i in range(1, 22))
        assert tc.get("/ads", params={"ids": too_many}).status_code == 422

        # Invalid non-numeric ID -> 422
        assert tc.get("/ads", params={"ids": "101,abc"}).status_code == 422


# -------------------------------------- 7. Enriched filters & PriceStats


def test_search_url_and_payload_with_owner_type_shippable_urgent():
    client = LeboncoinClient(make_settings())
    url = client._build_search_url(
        text="velo",
        category=None,
        location=None,
        lat=None,
        lng=None,
        radius=None,
        price_min=50,
        price_max=200,
        owner_type="private",
        shippable=True,
        urgent=True,
        sort="newest",
        page=1,
        url=None,
    )
    got = params_of(url)
    assert got["owner_type"] == "private"
    assert got["shippable"] == "1"
    assert got["urgent"] == "1"

    # Regression check: shippable=1 WITHOUT location must not crash lbc.utils.build_search_payload_with_url
    payload = client._build_search_payload(url, 20, 1)
    assert payload["owner_type"] == "private"
    assert payload["filters"]["location"]["shippable"] is True
    assert payload["filters"]["enums"]["urgent"] == ["1"]

    # Invalid owner_type raises LeboncoinInvalid
    with pytest.raises(LeboncoinInvalid):
        client._build_search_url(
            text="velo", category=None, location=None, lat=None, lng=None, radius=None,
            price_min=None, price_max=None, owner_type="company", shippable=None, urgent=None,
            sort="newest", page=1, url=None,
        )


def test_price_stats_computes_quartiles_mean_and_total(monkeypatch):
    settings = make_settings()
    client = LeboncoinClient(settings)
    captured_urls = []

    def fake_fetch_search(search_url, page_number, page_size):
        captured_urls.append(search_url)
        return {
            "total": 420,
            "max_pages": 12,
            "ads": [
                {"list_id": 1, "subject": "A", "price_cents": 1000},
                {"list_id": 2, "subject": "B", "price_cents": 2000},
                {"list_id": 3, "subject": "C", "price_cents": 3000},
                {"list_id": 4, "subject": "D", "price_cents": 4000},
                {"list_id": 5, "subject": "No price"},
            ] if page_number == 1 else [],
        }

    monkeypatch.setattr(client, "_fetch_search_json", fake_fetch_search)
    app = create_app(settings, client)
    with TestClient(app, headers={"X-API-Key": "api-secret"}) as tc:
        resp = tc.get("/price-stats", params={"text": "velo", "owner_type": "pro", "shippable": "true", "urgent": "true"})
        assert resp.status_code == 200
        stats = resp.json()["data"]
        assert stats["count"] == 4
        assert stats["sample_size"] == 5
        assert stats["total"] == 420
        assert stats["min"] == 10.0
        assert stats["max"] == 40.0
        assert stats["median"] == 25.0
        assert stats["mean"] == 25.0
        assert stats["p25"] == 17.5
        assert stats["p75"] == 32.5

    q = params_of(captured_urls[0])
    assert q["owner_type"] == "pro"
    assert q["shippable"] == "1"
    assert q["urgent"] == "1"


def test_price_stats_handles_single_and_empty_prices(monkeypatch):
    client = LeboncoinClient(make_settings())
    monkeypatch.setattr(
        client,
        "_fetch_search_json",
        lambda url, page, size: {"total": 1, "max_pages": 1, "ads": [{"list_id": 1, "subject": "One", "price_cents": 5000}] if page == 1 else []},
    )
    single = client.price_stats(text="one")
    assert single.count == 1 and single.min == 50.0 and single.p25 == 50.0 and single.p75 == 50.0 and single.mean == 50.0 and single.total == 1

    monkeypatch.setattr(client, "_fetch_search_json", lambda *a, **k: {"total": 0, "max_pages": 0, "ads": []})
    empty = client.price_stats(text="none")
    assert empty.count == 0 and empty.min is None and empty.p25 is None and empty.p75 is None and empty.mean is None and empty.total == 0


# -------------------------------------------- 8. Optional rate_limit & MCP


def test_rate_limit_disabled_by_default_and_enforced_when_configured():
    # Default rate_limit=0 never blocks
    s0 = make_settings()
    assert s0.rate_limit == 0
    app0 = create_app(s0, LeboncoinClient(s0))
    with TestClient(app0, headers={"X-API-Key": "api-secret"}) as tc:
        for _ in range(5):
            assert tc.get("/metadata").status_code == 200

    # Configured rate_limit=2 blocks 3rd call with 429
    s2 = make_settings(LBC_RATE_LIMIT=2)
    app2 = create_app(s2, LeboncoinClient(s2))
    with TestClient(app2, headers={"X-API-Key": "api-secret"}) as tc:
        assert tc.get("/metadata").status_code == 200
        assert tc.get("/metadata").status_code == 200
        assert tc.get("/metadata").status_code == 429


def _mcp_post(tc: TestClient, payload: dict, *, api_key: str | None = "mcp-secret"):
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if api_key is not None:
        headers["X-API-Key"] = api_key
    return tc.post("/mcp", json=payload, headers=headers)


def test_mcp_auth_and_all_tools(monkeypatch):
    settings = make_settings(API_KEY="api-secret", LBC_CONNECTOR_KEY="mcp-secret")
    client = LeboncoinClient(settings)

    monkeypatch.setattr(
        client,
        "_fetch_search_json",
        lambda url, page, size: {
            "total": 2,
            "max_pages": 1,
            "ads": [
                {"list_id": 10, "subject": "Velo A", "price_cents": 10000},
                {"list_id": 20, "subject": "Velo B", "price_cents": 20000},
            ] if page == 1 else [],
        },
    )

    def fake_ad(ad_id, *, include_body=True):
        if ad_id == "10":
            return {"list_id": 10, "subject": "Velo A", "body": "Super velo", "price_cents": 10000}
        if ad_id == "20":
            return {"list_id": 20, "subject": "Velo B", "body": "Bon velo", "price_cents": 20000}
        raise LeboncoinNotFound("Leboncoin resource not found")

    monkeypatch.setattr(client, "_fetch_ad_json", fake_ad)

    app = create_app(settings, client)
    with TestClient(app) as tc:
        init_req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1.0"},
            },
        }
        # Auth checks: missing or bad key -> 401; both LBC_CONNECTOR_KEY and API_KEY accepted
        assert _mcp_post(tc, init_req, api_key=None).status_code == 401
        assert _mcp_post(tc, init_req, api_key="wrong").status_code == 401
        assert _mcp_post(tc, init_req, api_key="api-secret").status_code == 200
        init_resp = _mcp_post(tc, init_req, api_key="mcp-secret")
        assert init_resp.status_code == 200
        assert init_resp.json()["result"]["serverInfo"]["name"] == "Leboncoin"

        # List tools
        list_resp = _mcp_post(tc, {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert list_resp.status_code == 200
        tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert tool_names == {
            "leboncoin_search",
            "leboncoin_ad",
            "leboncoin_ads",
            "leboncoin_price_stats",
            "leboncoin_metadata",
        }

        # Call leboncoin_search
        r_search = _mcp_post(
            tc,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "leboncoin_search", "arguments": {"text": "velo", "owner_type": "private", "shippable": True}},
            },
        )
        assert r_search.status_code == 200
        search_payload = json.loads(r_search.json()["result"]["content"][0]["text"])
        assert [i["id"] for i in search_payload["items"]] == [10, 20]

        # Call leboncoin_ad
        r_ad = _mcp_post(
            tc,
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "leboncoin_ad", "arguments": {"ad_id": 10}},
            },
        )
        assert r_ad.status_code == 200
        ad_payload = json.loads(r_ad.json()["result"]["content"][0]["text"])
        assert ad_payload["item"]["id"] == 10 and ad_payload["item"]["body"] == "Super velo"

        # Call leboncoin_ad not found -> isError
        r_404 = _mcp_post(
            tc,
            {
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "leboncoin_ad", "arguments": {"ad_id": 999}},
            },
        )
        assert r_404.status_code == 200
        assert r_404.json()["result"]["isError"] is True

        # Call leboncoin_ads
        r_ads = _mcp_post(
            tc,
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "leboncoin_ads", "arguments": {"ad_ids": [20, 999, 10]}},
            },
        )
        assert r_ads.status_code == 200
        ads_payload = json.loads(r_ads.json()["result"]["content"][0]["text"])
        assert [i["id"] for i in ads_payload["items"]] == [20, 10]
        assert "999" in ads_payload["errors"]

        # Call leboncoin_price_stats
        r_stats = _mcp_post(
            tc,
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "tools/call",
                "params": {"name": "leboncoin_price_stats", "arguments": {"text": "velo"}},
            },
        )
        assert r_stats.status_code == 200
        stats_payload = json.loads(r_stats.json()["result"]["content"][0]["text"])
        assert stats_payload["count"] == 2 and stats_payload["mean"] == 150.0 and stats_payload["p25"] == 125.0 and stats_payload["p75"] == 175.0

        # Call leboncoin_metadata
        r_meta = _mcp_post(
            tc,
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {"name": "leboncoin_metadata", "arguments": {}},
            },
        )
        assert r_meta.status_code == 200
        meta_payload = json.loads(r_meta.json()["result"]["content"][0]["text"])
        assert "sorts" in meta_payload and meta_payload["owner_types"] == ["private", "pro"]
