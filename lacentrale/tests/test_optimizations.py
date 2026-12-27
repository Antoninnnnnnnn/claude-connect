"""Tests for La Centrale optimizations: direct-first JS key extraction, PROXY_POOL_FILE,
search->listing raw cache sharing, batched /listings, and direct-first aggregations/geoloc.
"""

from __future__ import annotations

import json
from pathlib import Path

from app.centrale_client import (
    CentraleClient,
    LISTING_JS_FALLBACK,
    extract_api_key_from_js,
    extract_upstream_api_key,
)
from app.config import Settings


class FakeResp:
    def __init__(self, status: int, body: str | dict, *, headers: dict | None = None, size: int = 100):
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {"content-encoding": "gzip"}
        self.download_size = size
        self.cookies: dict[str, str] = {}

    def json(self):
        return self._body if isinstance(self._body, dict) else json.loads(self._body)


def test_extract_api_key_matches_react_app_search_api_key():
    js = 'foo=1,REACT_APP_SEARCH_API_KEY:"ABCDEFGH1234567890IJKLMNOPQRST",zipCodeDistance:"50km"'
    assert extract_api_key_from_js(js) == "ABCDEFGH1234567890IJKLMNOPQRST"


def test_extract_upstream_api_key_tries_direct_js_first_and_populates_distance_buckets(monkeypatch):
    settings = Settings(_env_file=None, API_KEY="k", CENTRALE_MIN_INTERVAL=0)
    client = CentraleClient(settings)
    calls: list[tuple[str, bool | None, bool]] = []

    def fake_request_text(url, *, json_accept, use_proxy=None, www=False, geoloc=False, kind=None):
        calls.append((url, use_proxy, www))
        return 'REACT_APP_SEARCH_API_KEY:"ABCDEFGH1234567890IJKLMNOPQRST",zipCodeDistance:"50km"'

    monkeypatch.setattr(client, "_request_text", fake_request_text)

    key = extract_upstream_api_key(client)
    assert key == "ABCDEFGH1234567890IJKLMNOPQRST"
    # Direct JS fetch only — never touched /listing HTML (Camoufox) or a proxy
    assert calls == [(LISTING_JS_FALLBACK, False, False)]
    # Distance buckets were parsed from the same JS download
    assert client._distance_buckets is not None
    assert client._distance_buckets[50] == "50km"


def test_proxy_pool_file_is_loaded_and_normalized(tmp_path: Path):
    pool_file = tmp_path / "proxies.txt"
    pool_file.write_text(
        "# comment\n"
        "http://proxy.example:8989:user1:pass1\n"
        "http://user2:pass2@proxy.example:8990\n",
        encoding="utf-8",
    )
    settings = Settings(
        _env_file=None,
        API_KEY="k",
        PROXY_POOL_FILE=str(pool_file),
    )
    urls = settings.proxy_urls()
    assert urls == [
        "http://user1:pass1@proxy.example:8989",
        "http://user2:pass2@proxy.example:8990",
    ]
    client = CentraleClient(settings)
    assert client.health_status()["proxy_count"] == 2
    assert client.health_status()["proxy_pool"]["lines"] == 2


def test_search_populates_raw_item_cache_for_zero_network_listing_lookup(monkeypatch):
    settings = Settings(
        _env_file=None,
        API_KEY="k",
        CENTRALE_MIN_INTERVAL=0,
        CENTRALE_UPSTREAM_API_KEY="TESTKEY12345678901234567890",
    )
    client = CentraleClient(settings)
    upstream_urls: list[str] = []

    def fake_get(url, *, prime_query=None, direct_first=False, kind="search"):
        upstream_urls.append(url)
        return FakeResp(
            200,
            {
                "total": 1,
                "hits": [
                    {
                        "item": {
                            "reference": "W103536434",
                            "price": 8900,
                            "vehicle": {"make": "RENAULT", "model": "ZOE", "year": 2020},
                        }
                    }
                ],
            },
        )

    monkeypatch.setattr(client, "_recherche_get", fake_get)

    search_res = client.search(make="RENAULT", model="ZOE", limit=5)
    assert len(search_res["items"]) == 1
    assert len(upstream_urls) == 1

    # /listing for a ref seen in /search answers from _raw_item_cache with ZERO upstream calls,
    # even across different flag combinations!
    listing_a = client.listing("W103536434", include_image=True, include_vehicle=True)
    listing_b = client.listing("W103536434", include_image=False, include_vehicle=False)
    assert listing_a["item"]["id"] == "W103536434"
    assert listing_b["item"]["price"] == 8900.0
    assert len(upstream_urls) == 1
    assert client.traffic()["cache_hits"] >= 2


def test_listings_batches_uncached_refs_into_single_upstream_call(monkeypatch):
    settings = Settings(
        _env_file=None,
        API_KEY="k",
        CENTRALE_MIN_INTERVAL=0,
        CENTRALE_UPSTREAM_API_KEY="TESTKEY12345678901234567890",
    )
    client = CentraleClient(settings)
    upstream_urls: list[str] = []

    def fake_get(url, *, prime_query=None, direct_first=False, kind="search"):
        upstream_urls.append(url)
        return FakeResp(
            200,
            {
                "total": 3,
                "hits": [
                    {"item": {"reference": "W1001", "price": 7000, "vehicle": {"make": "RENAULT", "model": "ZOE"}}},
                    {"item": {"reference": "W1002", "price": 8000, "vehicle": {"make": "PEUGEOT", "model": "208"}}},
                    {"item": {"reference": "E1003", "price": 9000, "vehicle": {"make": "TESLA", "model": "MODEL 3"}}},
                ],
            },
        )

    monkeypatch.setattr(client, "_recherche_get", fake_get)

    res = client.listings(["W1001", "W1002", "E1003"])
    assert [entry["ref"] for entry in res["items"]] == ["W1001", "W1002", "E1003"]
    assert res["errors"] == {}
    # 1 single batched upstream call instead of 3 separate calls
    assert len(upstream_urls) == 1
    assert "references=W1001%2CW1002%2CE1003" in upstream_urls[0]
    assert client.traffic()["batch_listing_calls"] == 1


def test_aggregations_try_direct_first_before_proxy(monkeypatch):
    settings = Settings(
        _env_file=None,
        API_KEY="k",
        CENTRALE_MIN_INTERVAL=0,
        CENTRALE_PROXIES="http://user:pass@proxy.example:8989",
        CENTRALE_UPSTREAM_API_KEY="TESTKEY12345678901234567890",
    )
    client = CentraleClient(settings)
    seen_proxies: list[str | None] = []

    class FakeSession:
        def __init__(self, **kw):
            self.headers = {}
            self.proxies: dict[str, str] = {}
            self.cookies = type("C", (), {"clear": lambda self: None})()

        def get(self, url, **kw):
            seen_proxies.append(self.proxies.get("https"))
            return FakeResp(200, {"total": 42, "aggs": {"REGION": []}})

        def close(self):
            pass

    monkeypatch.setattr("app.centrale_client.requests.Session", FakeSession)

    res = client.probe_aggregations(make="RENAULT", model="ZOE")
    assert res["status"] == 200
    assert seen_proxies == [None]  # went direct with 0 proxy bytes
