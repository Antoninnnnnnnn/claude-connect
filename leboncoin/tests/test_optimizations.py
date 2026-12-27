"""Tests for Leboncoin warm /_next/data JSON, limit-independent search cache, split ad cache, and API probe backoff."""

import json
import time

import pytest

from app.config import Settings
from app.lbc_client import LeboncoinClient, LeboncoinError, WEB_FALLBACK_SECONDS


SEARCH_URL = "https://www.leboncoin.fr/recherche?text=lego&sort=price&order=asc"


class FakeResp:
    def __init__(self, status: int, body: str | dict, *, headers: dict | None = None, size: int = 100):
        self.status_code = status
        self._body = body
        self.text = body if isinstance(body, str) else json.dumps(body)
        self.headers = headers or {"content-encoding": "gzip"}
        self.download_size = size

    def json(self):
        return self._body if isinstance(self._body, dict) else json.loads(self._body)


def html_next_data(build_id: str, page_props: dict) -> str:
    payload = {"buildId": build_id, "props": {"pageProps": page_props}}
    return f'<html><script id="__NEXT_DATA__" type="application/json">{json.dumps(payload)}</script></html>'


def test_warm_web_session_switches_to_next_data_json_and_recovers_on_404(client, monkeypatch):
    seen_urls: list[str] = []
    responses = iter([
        # 1st call: cold session -> HTML, learns buildId="b1"
        FakeResp(200, html_next_data("b1", {"searchData": {"ads": [{"list_id": 1}]}})),
        # 2nd call: warm session -> /_next/data/b1/recherche.json
        FakeResp(200, {"pageProps": {"searchData": {"ads": [{"list_id": 2}]}}}),
        # 3rd call: deploy rotated buildId -> /_next/data/b1/... returns 404 -> auto fallback to HTML with buildId="b2"
        FakeResp(404, "not found"),
        FakeResp(200, html_next_data("b2", {"ad": {"list_id": 99, "subject": "New"}})),
        # 4th call: uses new buildId="b2"
        FakeResp(200, {"pageProps": {"ad": {"list_id": 100, "subject": "Fast"}}}),
    ])

    class FakeSession:
        def __init__(self, **kw):
            self.proxies = {}
            self.closed = False

        def get(self, url, **kw):
            seen_urls.append(url)
            return next(responses)

        def close(self):
            self.closed = True

    monkeypatch.setattr("app.lbc_client.requests.Session", FakeSession)

    r1 = client._fetch_next_data("https://www.leboncoin.fr/recherche?text=a")
    r2 = client._fetch_next_data("https://www.leboncoin.fr/recherche?text=b")
    r3 = client._fetch_next_data("https://www.leboncoin.fr/ad/collection/99")
    r4 = client._fetch_next_data("https://www.leboncoin.fr/ad/collection/100")

    assert r1["props"]["pageProps"]["searchData"]["ads"][0]["list_id"] == 1
    assert r2["props"]["pageProps"]["searchData"]["ads"][0]["list_id"] == 2
    assert r3["props"]["pageProps"]["ad"]["list_id"] == 99
    assert r4["props"]["pageProps"]["ad"]["list_id"] == 100
    assert seen_urls == [
        "https://www.leboncoin.fr/recherche?text=a",
        "https://www.leboncoin.fr/_next/data/b1/recherche.json?text=b",
        "https://www.leboncoin.fr/_next/data/b1/ad/collection/99.json",
        "https://www.leboncoin.fr/ad/collection/99",
        "https://www.leboncoin.fr/_next/data/b2/ad/collection/100.json",
    ]
    assert client.traffic()["web_json"] == 2


def test_web_search_cache_is_reused_across_limits(client, monkeypatch):
    web_calls = 0

    def blocked(*a, **k):
        raise LeboncoinError("blocked: HTTP 403")

    def web(url):
        nonlocal web_calls
        web_calls += 1
        ads = [{"list_id": i, "subject": f"Item {i}"} for i in range(35)]
        return {"props": {"pageProps": {"searchData": {"total": 100, "max_pages": 3, "ads": ads}}}}

    monkeypatch.setattr(client, "_request_json", blocked)
    monkeypatch.setattr(client, "_fetch_next_data", web)

    small = client._fetch_search_json(SEARCH_URL, 1, 5)
    big = client._fetch_search_json(SEARCH_URL, 1, 20)
    full = client._fetch_search_json(SEARCH_URL, 1, 35)

    assert web_calls == 1
    assert len(small["ads"]) == 5
    assert len(big["ads"]) == 20
    assert len(full["ads"]) == 35


def test_separate_ad_cache_and_bodyless_search_summary_shortcut(monkeypatch):
    settings = Settings(
        _env_file=None,
        API_KEY="k",
        LBC_MIN_INTERVAL=0,
        LBC_CACHE_TTL=120,
        LBC_AD_CACHE_TTL=900,
        LBC_CACHE_MAX_ENTRIES=3,
        LBC_AD_CACHE_MAX_ENTRIES=20,
    )
    client = LeboncoinClient(settings)
    client._store_json("ad:77", {"list_id": 77, "subject": "Cached Ad", "body": "Full"})

    # Flood search cache beyond its 3-entry cap
    for i in range(10):
        client._store_json(f"https://www.leboncoin.fr/recherche?text={i}|35", {"ads": [{"list_id": 1000 + i, "subject": f"S{i}"}]})
        client._remember_search_ads([{"list_id": 1000 + i, "subject": f"S{i}", "body": ""}])

    # Cached ad was NOT evicted by search bursts
    assert len(client._next_data_cache) == 3
    assert client._cached_json("ad:77", ttl=900)["subject"] == "Cached Ad"

    # include_body=False hits search summary without upstream fetch
    monkeypatch.setattr(client, "_request_json", lambda *a, **k: pytest.fail("must not call API"))
    monkeypatch.setattr(client, "_fetch_next_data", lambda *a, **k: pytest.fail("must not call web"))
    summary = client._fetch_ad_json("1005", include_body=False)
    assert summary["subject"] == "S5"


def test_api_probe_uses_single_attempt_and_exponential_backoff(client, monkeypatch):
    seen_max_attempts: list[int | None] = []

    def blocked(method, url, **kwargs):
        seen_max_attempts.append(kwargs.get("max_attempts"))
        raise LeboncoinError("blocked: HTTP 403")

    monkeypatch.setattr(client, "_request_json", blocked)
    monkeypatch.setattr(
        client,
        "_fetch_next_data",
        lambda url: {"props": {"pageProps": {"ad": {"list_id": 1, "subject": "A"}}}},
    )

    # First block: full attempts (max_attempts=None), backoff = 600s
    client._fetch_ad_json("1")
    first_wait = client._web_until - time.monotonic()
    assert seen_max_attempts == [None]
    assert WEB_FALLBACK_SECONDS - 5 <= first_wait <= WEB_FALLBACK_SECONDS + 5

    # Simulate cooldown expiry -> probe uses max_attempts=1, backoff triples to 1800s
    client._web_until = 0.0
    client._fetch_ad_json("2")
    second_wait = client._web_until - time.monotonic()
    assert seen_max_attempts == [None, 1]
    assert WEB_FALLBACK_SECONDS * 3 - 5 <= second_wait <= WEB_FALLBACK_SECONDS * 3 + 5


def test_proxy_pool_reuses_warm_web_line_for_next_data_json(monkeypatch):
    proxies = ",".join(f"http://user:pass@proxy.example:800{i}" for i in range(10))
    settings = Settings(
        _env_file=None,
        API_KEY="k",
        LBC_PROXIES=proxies,
        LBC_PROXY_ALWAYS=True,
        LBC_PROXY_LINE_GAP=10.0,
        LBC_MIN_INTERVAL=0.0,
        LBC_CACHE_TTL=0,
    )
    client = LeboncoinClient(settings)
    seen: list[tuple[str, str]] = []
    responses = iter([
        FakeResp(200, html_next_data("b9", {"searchData": {"ads": [{"list_id": 1}]}})),
        FakeResp(200, {"pageProps": {"searchData": {"ads": [{"list_id": 2}]}}}),
        FakeResp(200, {"pageProps": {"ad": {"list_id": 3, "subject": "Bike"}}}),
    ])

    class FakeSession:
        def __init__(self, **kw):
            self.proxies = {}

        def get(self, url, **kw):
            seen.append((self.proxies.get("https", ""), url))
            return next(responses)

        def close(self):
            pass

    monkeypatch.setattr("app.lbc_client.requests.Session", FakeSession)

    client._fetch_next_data("https://www.leboncoin.fr/recherche?text=one")
    client._fetch_next_data("https://www.leboncoin.fr/recherche?text=two")
    client._fetch_next_data("https://www.leboncoin.fr/ad/collection/3")

    # All 3 calls stayed on the 1 warmed line: 1 HTML + 2 JSON (instead of 3 cold HTML sessions)
    assert len({px for px, _ in seen}) == 1
    assert seen[0][1] == "https://www.leboncoin.fr/recherche?text=one"
    assert seen[1][1] == "https://www.leboncoin.fr/_next/data/b9/recherche.json?text=two"
    assert seen[2][1] == "https://www.leboncoin.fr/_next/data/b9/ad/collection/3.json"
    assert client.traffic()["web_json"] == 2
    assert client.cache_stats()["web_sessions"] == 1


def test_request_json_preserves_blocked_signal_if_final_retry_is_proxy_error(monkeypatch):
    settings = Settings(_env_file=None, API_KEY="k", LBC_MIN_INTERVAL=0, LBC_MAX_RETRIES=1)
    client = LeboncoinClient(settings)
    outcomes = iter([FakeResp(403, {"url": "captcha"}), RuntimeError("Proxy CONNECT aborted")])

    class FakeSession:
        def __init__(self, **kw):
            self.headers = {}
            self.proxies = {}
            self.cookies = type("C", (), {"jar": [], "get": lambda *a: None})()

        def request(self, *a, **kw):
            item = next(outcomes)
            if isinstance(item, Exception):
                raise item
            return item

        def close(self):
            pass

    monkeypatch.setattr("app.lbc_client.requests.Session", FakeSession)
    with pytest.raises(LeboncoinError, match="blocked"):
        client._request_json("POST", "https://api.leboncoin.fr/finder/search", payload={})
