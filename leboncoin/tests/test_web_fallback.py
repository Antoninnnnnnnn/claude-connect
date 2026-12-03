import json

import pytest

from app.lbc_client import LeboncoinError, LeboncoinNotFound

SEARCH_URL = "https://www.leboncoin.fr/recherche?text=lego&sort=price&order=asc"


def web_page(ads=None, ad=None):
    page_props = {"searchData": {"total": 55, "max_pages": 2, "ads": ads or []}} if ad is None else {"ad": ad}
    return {"props": {"pageProps": page_props}}


def test_blocked_api_falls_back_to_the_website_and_skips_the_api_for_a_while(client, monkeypatch):
    calls = {"api": 0, "web": 0}

    def api(*args, **kwargs):
        calls["api"] += 1
        raise LeboncoinError("Leboncoin request failed after retries: blocked: HTTP 403")

    def web(url):
        calls["web"] += 1
        return web_page(ads=[{"list_id": n, "subject": f"Lego {n}"} for n in range(35)])

    monkeypatch.setattr(client, "_request_json", api)
    monkeypatch.setattr(client, "_fetch_next_data", web)
    first = client._fetch_search_json(SEARCH_URL, 1, 5)
    assert [a["list_id"] for a in first["ads"]] == [0, 1, 2, 3, 4] and first["total"] == 55 and first["max_pages"] == 2
    assert client.web_fallback_active()
    client._fetch_search_json(SEARCH_URL, 2, 10)
    assert calls == {"api": 1, "web": 2}  # the API is not tried again while the fallback window is open


def test_other_api_errors_are_not_masked_by_the_fallback(client, monkeypatch):
    monkeypatch.setattr(client, "_request_json", lambda *a, **k: (_ for _ in ()).throw(LeboncoinError("boom")))
    monkeypatch.setattr(client, "_fetch_next_data", lambda url: pytest.fail("web must not be used"))
    with pytest.raises(LeboncoinError):
        client._fetch_search_json(SEARCH_URL, 1, 5)


def test_page_number_goes_into_the_website_url(client):
    assert client._with_page(SEARCH_URL, 1) == SEARCH_URL
    assert client._with_page(SEARCH_URL, 3).endswith("&page=3")
    assert client._with_page(SEARCH_URL + "&page=2", 1).count("page=") == 0


def test_ad_is_read_from_its_web_page_when_the_api_is_blocked(client, monkeypatch):
    seen = []
    monkeypatch.setattr(client, "_request_json", lambda *a, **k: (_ for _ in ()).throw(LeboncoinError("x: blocked: HTTP 403")))
    monkeypatch.setattr(client, "_fetch_next_data", lambda url: seen.append(url) or web_page(ad={"list_id": 42, "subject": "Velo"}))
    assert client._fetch_ad_json("42")["subject"] == "Velo"
    assert seen == ["https://www.leboncoin.fr/ad/collection/42"]


def test_web_page_without_the_ad_is_a_not_found(client, monkeypatch):
    monkeypatch.setattr(client, "_request_json", lambda *a, **k: (_ for _ in ()).throw(LeboncoinError("blocked: HTTP 403")))
    monkeypatch.setattr(client, "_fetch_next_data", lambda url: web_page(ad={}))
    with pytest.raises(LeboncoinNotFound):
        client._fetch_ad_json("43")
    assert "43" in client._gone  # remembered as gone, never requested again


def test_next_data_is_extracted_from_the_page_and_a_captcha_page_is_retried(client, monkeypatch):
    class Response:
        def __init__(self, status, text):
            self.status_code, self.text, self.headers, self.download_size = status, text, {"content-encoding": "gzip"}, 100

    pages = iter([Response(403, "<html>geo.captcha-delivery.com</html>"),
                  Response(200, '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(web_page(ad={"list_id": 1})) + "</script>")])

    class Session:
        proxies = {}
        def get(self, *a, **k): return next(pages)
        def close(self): pass

    monkeypatch.setattr("app.lbc_client.requests.Session", lambda **k: Session())
    data = client._fetch_next_data("https://www.leboncoin.fr/ad/collection/1")
    assert data["props"]["pageProps"]["ad"]["list_id"] == 1
