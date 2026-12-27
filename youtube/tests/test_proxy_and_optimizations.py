"""Tests for ProxyPool, host:port:user:pass parsing, FieldMask fallback, bot-block retry, and direct captions."""

import json

import pytest
import requests
from youtube_transcript_api import IpBlocked, RequestBlocked

import app.light as light
from app import innertube
from app.config import Settings
from app.light import LightApi
from app.proxy_pool import ProxyPool, line_label, load_proxy_file, parse_proxy_line
from app.yt_client import TimeoutSession, YouTubeClient, YouTubeError
from conftest import FakeTrack


VID = "dQw4w9WgXcQ"


# --------------------------------------------------------------- proxy parsing


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("http://user:pass@1.2.3.4:8080", "http://user:pass@1.2.3.4:8080"),
        ("http://1.2.3.4:8080:user:pass", "http://user:pass@1.2.3.4:8080"),
        ("1.2.3.4:8080:user:pass", "http://user:pass@1.2.3.4:8080"),
        ("socks5://host:1080:u:p:with:colon", "socks5://u:p:with:colon@host:1080"),
        ("  # comment ", None),
        ("", None),
    ],
)
def test_parse_proxy_line(raw, expected):
    assert parse_proxy_line(raw) == expected


def test_load_proxy_file_and_config(tmp_path):
    pool_file = tmp_path / "proxies.txt"
    pool_file.write_text("# header\nhttp://h1:8000:u1:p1\nhttp://h1:8000:u1:p1\nhttp://u2:p2@h2:8001\n", encoding="utf-8")
    assert load_proxy_file(str(pool_file)) == ["http://u1:p1@h1:8000", "http://u2:p2@h2:8001"]
    cfg = Settings(_env_file=None, API_KEY="k", PROXY_POOL_FILE=str(pool_file))
    assert cfg.proxy_urls() == ["http://u1:p1@h1:8000", "http://u2:p2@h2:8001"]


def test_line_label_hides_credentials():
    assert line_label(None) == "direct"
    assert line_label("http://user:secret@proxy.example:8000") == "proxy.example:8000"
    assert "secret" not in line_label("http://user-session-abcdef123:secret@proxy.example:8000")


# ------------------------------------------------------------------ proxy pool


def test_pool_rests_player_scope_without_blocking_search():
    pool = ProxyPool(["http://p1", "http://p2"], rest=300.0)
    assert pool.pick(scope="player") == "http://p1"
    pool.rest("http://p1", scope="player")
    # Player skips p1, picks p2
    assert pool.pick(scope="player") == "http://p2"
    # Search can still use p1
    assert pool.pick(scope="search") == "http://p1"


def test_pool_all_scope_rests_every_scope():
    pool = ProxyPool(["http://p1", "http://p2"], rest=300.0)
    pool.pick()
    pool.rest("http://p1", scope="all")
    assert pool.pick(scope="search") == "http://p2"
    assert pool.pick(scope="player") == "http://p2"


# --------------------------------------------------------------- light 403 html


def make_resp(status, body, content_type="application/json"):
    r = requests.Response()
    r.status_code = status
    r.headers["Content-Type"] = content_type
    r._content = body.encode() if isinstance(body, str) else json.dumps(body).encode()
    return r


class StubSession(requests.Session):
    def __init__(self, resp):
        super().__init__()
        self._resp = resp

    def post(self, url, **kwargs):
        return self._resp


def test_light_403_html_is_ip_blocked_not_watch_fallback(monkeypatch):
    monkeypatch.setattr(light, "full_api_factory", lambda *a: pytest.fail("must not fall back to watch page on HTML 403"))
    resp = make_resp(403, "<html><head><title>Sorry...</title></head><body>blocked</body></html>", "text/html; charset=UTF-8")
    with pytest.raises(IpBlocked):
        LightApi(StubSession(resp), None).list(VID)


# ----------------------------------------------------------- video LOGIN_REQUIRED


def test_is_bot_block_detection():
    assert innertube.is_bot_block({"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}})
    assert innertube.is_bot_block({"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Connectez-vous pour confirmer que vous n'êtes pas un robot"}})
    assert not innertube.is_bot_block({"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "This video may be inappropriate for some users."}})
    assert not innertube.is_bot_block({"playabilityStatus": {"status": "LOGIN_REQUIRED"}, "videoDetails": {"videoId": VID}})
    assert not innertube.is_bot_block({"playabilityStatus": {"status": "ERROR"}})


def test_video_login_required_rotates_proxy_and_rests_player_only(settings, monkeypatch):
    settings.yt_proxies = "http://p1,http://p2"
    seen_proxies = []

    def fake_post(self, url, **kwargs):
        seen_proxies.append(self.proxies.get("https"))
        if len(seen_proxies) == 1:
            return make_resp(200, {"playabilityStatus": {"status": "LOGIN_REQUIRED", "reason": "Sign in to confirm you're not a bot"}})
        return make_resp(200, {"playabilityStatus": {"status": "UNPLAYABLE"}, "videoDetails": {"videoId": VID, "title": "Ok"}})

    monkeypatch.setattr(TimeoutSession, "post", fake_post)
    client = YouTubeClient(settings)
    data = client.video(VID)
    assert data["title"] == "Ok"
    assert seen_proxies == ["http://p1", "http://p2"]
    assert client.stats()["proxy_pool"]["resting_player"] == 1
    assert client.stats()["proxy_pool"]["resting"] == 0


# ------------------------------------------------------- FieldMask & fallback


def test_search_uses_field_mask_and_falls_back_on_400(settings, monkeypatch):
    masks = []

    def fake_post(self, url, **kwargs):
        mask = (kwargs.get("headers") or {}).get("X-Goog-FieldMask")
        masks.append(mask)
        if mask is not None:
            return make_resp(400, {"error": {"code": 400}})
        return make_resp(
            200,
            {
                "contents": {
                    "twoColumnSearchResultsRenderer": {
                        "primaryContents": {
                            "sectionListRenderer": {
                                "contents": [{"itemSectionRenderer": {"contents": [{"videoRenderer": {"videoId": VID, "title": {"simpleText": "Hi"}}}]}}]
                            }
                        }
                    }
                }
            },
        )

    monkeypatch.setattr(TimeoutSession, "post", fake_post)
    client = YouTubeClient(settings)
    res = client.search("q", type="video", duration=None, upload=None, sort=None, limit=5, cursor=None)
    assert masks == [innertube.SEARCH_FIELD_MASK, None]
    assert res["items"][0]["id"] == VID


# ------------------------------------------------------- per-scope direct cooldown


def test_direct_cooldown_is_per_scope(make_client, monkeypatch):
    client, factory = make_client(
        RequestBlocked(VID),
        [FakeTrack("en", "English")],
        yt_proxies="http://p1",
        yt_direct_first=True,
        yt_direct_cooldown=600,
        yt_cache_ttl=0,
    )
    # First player call tries direct (fails -> cools player direct) then p1 (succeeds).
    client.languages(VID)
    assert factory.calls == [None, "http://p1"]
    assert client.stats()["direct_cooldown"] == ["player"]
    # Second player call skips direct immediately.
    client.languages(VID)
    assert factory.calls == [None, "http://p1", "http://p1"]
    # Browse scope is NOT cooled down: still allowed direct.
    assert client._direct_allowed("browse") is True
    assert client._direct_allowed("player") is False


# ------------------------------------------------------------ direct captions


def test_timeout_session_fetches_timedtext_direct_before_proxy(monkeypatch):
    direct_calls = []
    proxied_calls = []

    def fake_direct_get(self, url, **kwargs):
        direct_calls.append(url)
        return make_resp(200, '<?xml version="1.0"?><transcript><text start="0" dur="1">hi</text></transcript>', "text/xml")

    def fake_super_request(self, method, url, **kwargs):
        proxied_calls.append(url)
        return make_resp(200, "proxied", "text/xml")

    monkeypatch.setattr(requests.Session, "get", fake_direct_get)
    monkeypatch.setattr(requests.Session, "request", fake_super_request)

    sess = TimeoutSession(10.0, direct_captions=True, route_label="p1")
    sess.proxies = {"http": "http://p1", "https": "http://p1"}
    resp = sess.request("GET", "https://www.youtube.com/api/timedtext?v=abc&lang=en")
    assert resp.status_code == 200 and b"<transcript>" in resp.content
    assert len(direct_calls) == 1 and proxied_calls == []


def test_timeout_session_timedtext_falls_back_to_proxy_on_block(monkeypatch):
    blocked_called = []
    proxied_calls = []

    def fake_direct_get(self, url, **kwargs):
        return make_resp(403, "<html>Sorry...</html>", "text/html")

    def fake_super_request(self, method, url, **kwargs):
        proxied_calls.append(url)
        return make_resp(200, '<?xml version="1.0"?><transcript/>', "text/xml")

    monkeypatch.setattr(requests.Session, "get", fake_direct_get)
    monkeypatch.setattr(requests.Session, "request", fake_super_request)

    sess = TimeoutSession(
        10.0,
        direct_captions=True,
        route_label="p1",
        on_direct_captions_block=lambda: blocked_called.append(True),
    )
    sess.proxies = {"http": "http://p1", "https": "http://p1"}
    resp = sess.request("GET", "https://www.youtube.com/api/timedtext?v=abc&lang=en")
    assert resp.status_code == 200 and b"<transcript/>" in resp.content
    assert blocked_called == [True] and len(proxied_calls) == 1
