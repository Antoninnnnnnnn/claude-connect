"""Unit tests for proxy line_label, batch /videos + video cache TTL, chapters,
transcript search, /comments, rate limiting, and the native /mcp connector."""

import json
import threading
import time
from pathlib import Path

import pytest
import requests
from fastapi.testclient import TestClient

import app.main as main
from app import innertube
from app.config import Settings, get_settings
from app.formatting import search_snippets
from app.proxy_pool import line_label
from app.yt_client import TimeoutSession, YouTubeClient, YouTubeError
from conftest import FakeApiFactory, FakeSnippet, FakeTrack


FIXTURES = Path(__file__).parent / "fixtures"
VID1 = "dQw4w9WgXcQ"
VID2 = "aircAruvnKk"
VID3 = "9bZkp7q19f0"


def make_resp(status: int, payload: dict) -> requests.Response:
    r = requests.Response()
    r.status_code = status
    r.headers["Content-Type"] = "application/json"
    r._content = json.dumps(payload).encode("utf-8")
    return r


def player_payload(video_id: str, title: str = "Title", description: str = "") -> dict:
    return {
        "playabilityStatus": {"status": "UNPLAYABLE"},
        "videoDetails": {
            "videoId": video_id,
            "title": title,
            "author": "Author",
            "channelId": "UCYO_jab_esuFRV4b17AJtAw",
            "lengthSeconds": "120",
            "viewCount": "1000",
            "shortDescription": description,
        },
        "microformat": {"playerMicroformatRenderer": {"publishDate": "2026-01-01", "category": "Education"}},
    }


def comments_initial_payload(top_token: str | None = "TOP_TOK", newest_token: str | None = None) -> dict:
    if top_token is None and newest_token is None:
        return {"contents": {"twoColumnWatchNextResults": {"results": {"results": {"contents": []}}}}}
    payload: dict = {
        "contents": {
            "twoColumnWatchNextResults": {
                "results": {
                    "results": {
                        "contents": [
                            {
                                "itemSectionRenderer": {
                                    "sectionIdentifier": "comment-item-section",
                                    "contents": [
                                        {
                                            "continuationItemRenderer": {
                                                "continuationEndpoint": {"continuationCommand": {"token": top_token}}
                                            }
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                }
            }
        }
    }
    if newest_token:
        payload["engagementPanels"] = [
            {
                "engagementPanelSectionListRenderer": {
                    "panelIdentifier": "engagement-panel-comments-section",
                    "header": {
                        "engagementPanelTitleHeaderRenderer": {
                            "menu": {
                                "sortFilterSubMenuRenderer": {
                                    "subMenuItems": [
                                        {"serviceEndpoint": {"continuationCommand": {"token": top_token}}},
                                        {"serviceEndpoint": {"continuationCommand": {"token": newest_token}}},
                                    ]
                                }
                            }
                        }
                    },
                }
            }
        ]
    return payload


def comments_entity_page(items: list[dict], next_token: str | None = None, sort_tokens: tuple[str, str] | None = None) -> dict:
    mutations = []
    continuation_items = []
    # Intentionally store mutations in reverse order to verify commentThreadRenderer ordering wins.
    for idx, item in enumerate(items):
        key = f"COMMENT_KEY_{idx}"
        continuation_items.append({"commentThreadRenderer": {"commentViewModel": {"commentViewModel": {"commentKey": key}}}})
        mutations.insert(
            0,
            {
                "entityKey": key,
                "payload": {
                    "commentEntityPayload": {
                        "key": key,
                        "properties": {
                            "commentId": f"cid_{idx}",
                            "content": {"content": item["text"]},
                            "publishedTime": item.get("published", "1 day ago"),
                        },
                        "author": {"displayName": item.get("author", "@user")},
                        "toolbar": {
                            "likeCountNotliked": item.get("likes", ""),
                            "replyCount": str(item.get("reply_count", "")),
                        },
                    }
                },
            },
        )
    if next_token:
        continuation_items.append(
            {"continuationItemRenderer": {"continuationEndpoint": {"continuationCommand": {"token": next_token}}}}
        )
    endpoints: list[dict] = [{"reloadContinuationItemsCommand": {"continuationItems": continuation_items}}]
    if sort_tokens:
        endpoints.append(
            {
                "reloadContinuationItemsCommand": {
                    "continuationItems": [
                        {
                            "commentsHeaderRenderer": {
                                "sortMenu": {
                                    "sortFilterSubMenuRenderer": {
                                        "subMenuItems": [
                                            {"serviceEndpoint": {"continuationCommand": {"token": sort_tokens[0]}}},
                                            {"serviceEndpoint": {"continuationCommand": {"token": sort_tokens[1]}}},
                                        ]
                                    }
                                }
                            }
                        }
                    ]
                }
            }
        )
    return {
        "onResponseReceivedEndpoints": endpoints,
        "frameworkUpdates": {"entityBatchUpdate": {"mutations": mutations}},
    }


def comments_legacy_page(items: list[dict], next_token: str | None = None) -> dict:
    cont_items = []
    for item in items:
        cont_items.append(
            {
                "commentThreadRenderer": {
                    "comment": {
                        "commentRenderer": {
                            "authorText": {"simpleText": item["author"]},
                            "contentText": {"runs": [{"text": item["text"]}]},
                            "publishedTimeText": {"runs": [{"text": item["published"]}]},
                            "voteCount": {"simpleText": item["likes"]},
                            "replyCount": item["reply_count"],
                        }
                    }
                }
            }
        )
    if next_token:
        cont_items.append(
            {"continuationItemRenderer": {"continuationEndpoint": {"continuationCommand": {"token": next_token}}}}
        )
    return {"onResponseReceivedEndpoints": [{"appendContinuationItemsAction": {"continuationItems": cont_items}}]}


# --------------------------------------------------------------- 1. line_label


@pytest.mark.parametrize(
    "url,expected",
    [
        (None, "direct"),
        ("", "direct"),
        ("http://u-country-fr-session-6k7yab-time-30:secret@gw.evomi.com:1000", "session-6k7yab"),
        ("http://u-country-fr-session-9z1xbc-time-30:secret@gw.evomi.com:1000", "session-9z1xbc"),
        ("http://user-session-abcdef123:secret@proxy.example:8000", "session-abcdef123"),
        ("http://user-session-xyz@proxy.example:8000", "session-xyz"),
        ("http://user-session-:secret@proxy.example:8000", "proxy.example:8000"),
        ("http://user:session-secret@proxy.example:8000", "proxy.example:8000"),
        ("http://user:secret@proxy.example:8000", "proxy.example:8000"),
    ],
)
def test_line_label_extracts_session_token_cleanly(url, expected):
    assert line_label(url) == expected


# ----------------------------------------------- 2. config, video TTL & /videos


def test_config_new_settings_defaults_and_aliases():
    default_cfg = Settings(_env_file=None, API_KEY="k")
    assert default_cfg.yt_video_cache_ttl == 3600.0
    assert default_cfg.connector_key == ""
    assert default_cfg.rate_limit == 0

    custom_cfg = Settings(
        _env_file=None,
        API_KEY="k",
        YT_VIDEO_CACHE_TTL=7200,
        YT_CONNECTOR_KEY="conn-secret",
        YT_RATE_LIMIT=30,
    )
    assert custom_cfg.yt_video_cache_ttl == 7200.0
    assert custom_cfg.connector_key == "conn-secret"
    assert custom_cfg.rate_limit == 30


def test_video_cache_uses_yt_video_cache_ttl_independently(settings, monkeypatch):
    calls = 0

    def fake_post(self, url, **kwargs):
        nonlocal calls
        calls += 1
        return make_resp(200, player_payload(VID1, title=f"Title {calls}"))

    monkeypatch.setattr(TimeoutSession, "post", fake_post)

    # Video stays cached even when browse TTL is very short.
    settings.yt_browse_cache_ttl = 0.02
    settings.yt_video_cache_ttl = 60.0
    client = YouTubeClient(settings)
    assert client.video(VID1)["title"] == "Title 1"
    time.sleep(0.05)
    assert client.video(VID1)["title"] == "Title 1"
    assert calls == 1

    # Video expires according to yt_video_cache_ttl even when browse TTL is long.
    settings.yt_browse_cache_ttl = 600.0
    settings.yt_video_cache_ttl = 0.03
    client2 = YouTubeClient(settings)
    assert client2.video(VID1)["title"] == "Title 2"
    time.sleep(0.05)
    assert client2.video(VID1)["title"] == "Title 3"
    assert calls == 3


def test_videos_batch_parallel_preserves_order_and_collects_errors(settings, monkeypatch):
    active = 0
    max_active = 0
    lock = threading.Lock()
    delays = {VID1: 0.06, VID2: 0.01, VID3: 0.03}

    def fake_video(self, video_id: str):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(delays.get(video_id, 0.01))
            if video_id == VID2:
                raise YouTubeError(404, "video_unavailable", "Video unavailable.")
            return {"id": video_id, "title": f"Title {video_id}"}
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(YouTubeClient, "video", fake_video)
    client = YouTubeClient(settings)

    result = client.videos(
        [f"https://youtu.be/{VID1}", VID2, "not-a-valid-video", VID3, VID1],
        max_workers=2,
    )
    assert [item["id"] for item in result["items"]] == [VID1, VID3]
    assert result["count"] == 2
    assert VID2 in result["errors"] and result["errors"][VID2]["error_code"] == "video_unavailable"
    assert "not-a-valid-video" in result["errors"]
    assert result["errors"]["not-a-valid-video"]["error_code"] == "invalid_video_id"
    assert max_active <= 2


def test_videos_batch_rejects_over_20_ids(settings):
    client = YouTubeClient(settings)
    with pytest.raises(YouTubeError) as exc:
        client.videos([VID1] * 21)
    assert exc.value.status == 422 and exc.value.code == "too_many_videos"


# --------------------------------------------------------------- 3. chapters


def test_parse_chapters_from_real_player_fixture():
    payload = json.loads((FIXTURES / "player.json").read_text(encoding="utf-8"))
    data = innertube.parse_video(payload)
    chapters = data["chapters"]
    assert len(chapters) == 12
    assert chapters[0] == {"start_seconds": 0, "timestamp": "0:00", "title": "Introduction example"}
    assert chapters[-1] == {"start_seconds": 17 * 60 + 3, "timestamp": "17:03", "title": "ReLU vs Sigmoid"}
    assert all("Correction" not in c["title"] for c in chapters)


def test_parse_chapters_various_formats_and_hour_timestamps():
    desc = "Intro text\n0:00 Intro\n02:15 Part 1\n1:05:30 - Outro\n"
    chapters = innertube.parse_chapters(desc)
    assert chapters == [
        {"start_seconds": 0, "timestamp": "0:00", "title": "Intro"},
        {"start_seconds": 135, "timestamp": "02:15", "title": "Part 1"},
        {"start_seconds": 3930, "timestamp": "1:05:30", "title": "Outro"},
    ]


@pytest.mark.parametrize(
    "desc",
    [
        None,
        "",
        "Just a normal video description without timestamps.",
        "0:00 Only one chapter",
        "5:00 Later part\n2:00 Earlier part",
        "0:00 Same\n0:00 Duplicate",
    ],
)
def test_parse_chapters_omitted_when_invalid_or_absent(desc):
    assert innertube.parse_chapters(desc) is None
    parsed = innertube.parse_video(player_payload(VID1, description=desc or ""))
    assert "chapters" not in parsed


def test_parse_chapters_keeps_valid_block_despite_out_of_order_note():
    desc = "0:00 Intro\n1:00 Main\n4:30 Outro\n\nErrata:\n2:00 Fixed typo"
    chapters = innertube.parse_chapters(desc)
    assert [c["start_seconds"] for c in chapters] == [0, 60, 270]


# -------------------------------------------------------- 4. transcript search


def test_search_snippets_case_and_accent_insensitive_and_multiword():
    snippets = [
        {"start": 0.0, "duration": 3.0, "text": "Bienvenue dans ce cours"},
        {"start": 3.0, "duration": 4.0, "text": "Aujourd'hui on étudie les Réseaux de neurones"},
        {"start": 7.0, "duration": 3.0, "text": "et l'apprentissage profond"},
        {"start": 10.0, "duration": 3.0, "text": "Prenez un café"},
        {"start": 13.0, "duration": 3.0, "text": "pour la suite"},
    ]
    res = search_snippets(snippets, "reseaux neurones", context_segments=1)
    assert res["query"] == "reseaux neurones"
    assert res["match_count"] == 1
    match = res["matches"][0]
    assert match["start"] == 3.0 and match["duration"] == 4.0
    assert match["text"] == "Aujourd'hui on étudie les Réseaux de neurones"
    assert "Bienvenue" in match["context"] and "apprentissage profond" in match["context"]

    # Accent folding single word, context_segments=0
    cafe = search_snippets(snippets, "CAFE", context_segments=0)
    assert cafe["match_count"] == 1
    assert cafe["matches"][0]["context"] == "Prenez un café"

    # Phrase straddling two adjacent segments
    straddle = search_snippets(snippets, "neurones et l'apprentissage", context_segments=0)
    assert straddle["match_count"] == 1
    assert straddle["matches"][0]["start"] == 3.0


def test_client_transcript_with_query_does_not_pollute_cache(make_client):
    track = FakeTrack(
        "fr",
        "French",
        snippets=[
            FakeSnippet("Bonjour à tous", 0.0, 2.0),
            FakeSnippet("Parlons d'élèves et d'école", 2.0, 3.0),
            FakeSnippet("Merci beaucoup", 5.0, 2.0),
        ],
    )
    client, factory = make_client([track])
    with_q = client.transcript(VID1, languages=["fr"], q="eleves", context_segments=1)
    assert with_q["match_count"] == 1
    assert with_q["matches"][0]["start"] == 2.0
    # Subsequent normal call hits cache and does NOT contain search fields.
    plain = client.transcript(VID1, languages=["fr"])
    assert plain["cached"] is True
    assert "matches" not in plain
    assert len(factory.calls) == 1


# --------------------------------------------------------------- 5. comments


def test_comments_entity_payload_ordering_pagination_and_caching(settings, monkeypatch):
    calls = []

    def fake_post(self, url, **kwargs):
        body = kwargs["json"]
        calls.append((url, body))
        if body.get("videoId") == VID1:
            return make_resp(200, comments_initial_payload("C_PAGE1"))
        if body.get("continuation") == "C_PAGE1":
            return make_resp(
                200,
                comments_entity_page(
                    [
                        {"author": "@alice", "text": "First!", "likes": "1.2K", "published": "2 days ago", "reply_count": "12"},
                        {"author": "@bob", "text": "Second!", "likes": "5", "published": "1 day ago", "reply_count": ""},
                    ],
                    next_token="C_PAGE2",
                ),
            )
        if body.get("continuation") == "C_PAGE2":
            return make_resp(
                200,
                comments_entity_page(
                    [
                        {"author": "@carol", "text": "Third!", "likes": "", "published": "3 hours ago", "reply_count": "1"},
                        {"author": "@dave", "text": "Fourth!", "likes": "2", "published": "1 hour ago", "reply_count": "0"},
                    ]
                ),
            )
        raise AssertionError(f"unexpected call: {body}")

    monkeypatch.setattr(TimeoutSession, "post", fake_post)
    client = YouTubeClient(settings)
    data = client.comments(VID1, limit=3, sort="top")
    assert data == {
        "video_id": VID1,
        "count": 3,
        "comments": [
            {"author": "@alice", "text": "First!", "likes": "1.2K", "published": "2 days ago", "reply_count": 12},
            {"author": "@bob", "text": "Second!", "likes": "5", "published": "1 day ago", "reply_count": 0},
            {"author": "@carol", "text": "Third!", "likes": "0", "published": "3 hours ago", "reply_count": 1},
        ],
    }
    assert len(calls) == 3
    assert all(url.endswith("/youtubei/v1/next") for url, _ in calls)

    # Cached on repeat call (0 extra upstream requests).
    again = client.comments(VID1, limit=3, sort="top")
    assert again == data
    assert len(calls) == 3


def test_comments_legacy_renderer_and_sort_newest_and_disabled(settings, monkeypatch):
    def fake_innertube(self, endpoint, body, label, headers=None):
        assert endpoint == "next"
        if body == {"videoId": VID1}:
            return comments_initial_payload("TOP_T", newest_token="NEW_T")
        if body == {"continuation": "NEW_T"}:
            return comments_legacy_page(
                [{"author": "@newbie", "text": "Just posted", "likes": "1", "published": "1 minute ago", "reply_count": 0}]
            )
        if body == {"videoId": VID2}:
            return comments_initial_payload(None, None)
        raise AssertionError(f"unexpected: {body}")

    monkeypatch.setattr(YouTubeClient, "_innertube", fake_innertube)
    client = YouTubeClient(settings)
    newest = client.comments(VID1, limit=10, sort="newest")
    assert newest["count"] == 1 and newest["comments"][0]["author"] == "@newbie"

    disabled = client.comments(VID2, limit=10, sort="top")
    assert disabled == {"video_id": VID2, "count": 0, "comments": []}


def test_comments_uses_direct_first_then_proxy_fallback(settings, monkeypatch):
    settings.yt_proxies = "http://p1"
    settings.yt_direct_first = True
    routes = []

    def fake_post(self, url, **kwargs):
        routes.append(self.proxies.get("https"))
        if len(routes) == 1:
            return make_resp(429, {})
        body = kwargs["json"]
        if body.get("videoId"):
            return make_resp(200, comments_initial_payload("TOK1"))
        return make_resp(200, comments_entity_page([{"author": "@ok", "text": "hi", "likes": "3"}]))

    monkeypatch.setattr(TimeoutSession, "post", fake_post)
    client = YouTubeClient(settings)
    res = client.comments(VID1, limit=5)
    assert res["count"] == 1
    assert routes == [None, "http://p1", "http://p1"]


# ------------------------------------------- 6. HTTP endpoints & MCP connector


@pytest.fixture
def full_api(settings, monkeypatch):
    settings.connector_key = "yt-connector-secret"
    factory = FakeApiFactory(
        [
            FakeTrack(
                "fr",
                "French",
                snippets=[
                    FakeSnippet("Introduction au sujet", 0.0, 4.0),
                    FakeSnippet("Les réseaux de neurones expliqués", 4.0, 5.0),
                    FakeSnippet("Conclusion finale", 9.0, 3.0),
                ],
            )
        ]
    )
    client = YouTubeClient(settings, api_factory=factory)

    def fake_innertube(self, endpoint, body, label, headers=None):
        if endpoint == "player":
            vid = body["videoId"]
            if vid == VID3:
                return {"playabilityStatus": {"status": "ERROR"}}
            return player_payload(vid, title=f"Video {vid}", description="0:00 Start\n1:30 Middle")
        if endpoint == "search":
            return {
                "contents": {
                    "twoColumnSearchResultsRenderer": {
                        "primaryContents": {
                            "sectionListRenderer": {
                                "contents": [
                                    {
                                        "itemSectionRenderer": {
                                            "contents": [{"videoRenderer": {"videoId": VID1, "title": {"simpleText": "Found"}}}]
                                        }
                                    }
                                ]
                            }
                        }
                    }
                }
            }
        if endpoint == "next":
            if body.get("videoId"):
                return comments_initial_payload("C1")
            return comments_entity_page(
                [{"author": "@viewer", "text": "Great explanation!", "likes": "42", "published": "2h ago", "reply_count": "3"}]
            )
        if endpoint == "browse":
            if body.get("browseId", "").startswith("VL"):
                return {
                    "metadata": {"playlistMetadataRenderer": {"title": "My Playlist"}},
                    "contents": {
                        "twoColumnBrowseResultsRenderer": {
                            "tabs": [
                                {
                                    "tabRenderer": {
                                        "content": {
                                            "sectionListRenderer": {
                                                "contents": [
                                                    {
                                                        "itemSectionRenderer": {
                                                            "contents": [
                                                                {
                                                                    "playlistVideoListRenderer": {
                                                                        "contents": [{"videoRenderer": {"videoId": VID1, "title": {"simpleText": "P1"}}}]
                                                                    }
                                                                }
                                                            ]
                                                        }
                                                    }
                                                ]
                                            }
                                        }
                                    }
                                }
                            ]
                        }
                    },
                }
            return {
                "metadata": {"channelMetadataRenderer": {"externalId": "UCYO_jab_esuFRV4b17AJtAw", "title": "3Blue1Brown"}},
                "contents": {
                    "twoColumnBrowseResultsRenderer": {
                        "tabs": [
                            {
                                "tabRenderer": {
                                    "content": {
                                        "richGridRenderer": {
                                            "contents": [
                                                {"richItemRenderer": {"content": {"videoRenderer": {"videoId": VID1, "title": {"simpleText": "ChanVid"}}}}}
                                            ]
                                        }
                                    }
                                }
                            }
                        ]
                    }
                },
            }
        raise AssertionError(f"unexpected endpoint {endpoint}: {body}")

    monkeypatch.setattr(YouTubeClient, "_innertube", fake_innertube)
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "youtube", client)
    main._rate_window.clear()
    main.app.dependency_overrides[get_settings] = lambda: settings
    with TestClient(main.app) as http_client:
        http_client.headers["X-API-Key"] = settings.api_key
        yield http_client
    main.app.dependency_overrides.clear()
    main._rate_window.clear()


def test_http_videos_and_comments_and_transcript_search(full_api):
    # GET /videos
    res = full_api.get("/videos", params={"ids": f"{VID1},{VID3},{VID2}"})
    assert res.status_code == 200
    data = res.json()["data"]
    assert [item["id"] for item in data["items"]] == [VID1, VID2]
    assert data["items"][0]["chapters"][1] == {"start_seconds": 90, "timestamp": "1:30", "title": "Middle"}
    assert VID3 in data["errors"]

    assert full_api.get("/videos", params={"ids": ",".join([VID1] * 21)}).status_code == 422
    assert full_api.get("/videos", params={"ids": " , "}).status_code == 422

    # GET /transcript?v=...&q=...
    search_res = full_api.get("/transcript", params={"v": VID1, "q": "reseaux", "context_segments": 1})
    assert search_res.status_code == 200
    sdata = search_res.json()["data"]
    assert sdata["query"] == "reseaux" and sdata["match_count"] == 1
    assert sdata["matches"][0]["start"] == 4.0
    assert "Introduction" in sdata["matches"][0]["context"] and "Conclusion" in sdata["matches"][0]["context"]
    assert "text" not in sdata and "segments" not in sdata

    # GET /comments?v=...&limit=20
    comm_res = full_api.get("/comments", params={"v": VID1, "limit": 20})
    assert comm_res.status_code == 200
    cdata = comm_res.json()["data"]
    assert cdata["video_id"] == VID1 and cdata["count"] == 1
    assert cdata["comments"][0] == {
        "author": "@viewer",
        "text": "Great explanation!",
        "likes": "42",
        "published": "2h ago",
        "reply_count": 3,
    }


def test_mcp_auth_and_all_eight_tools(full_api):
    def rpc(method: str, **params):
        return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}

    base_headers = {"Accept": "application/json, text/event-stream"}

    # Missing / wrong key -> 401
    assert full_api.post("/mcp", headers={**base_headers, "X-API-Key": "wrong"}, json=rpc("tools/list")).status_code == 401

    # Both API_KEY and YT_CONNECTOR_KEY are accepted on /mcp
    for key in ("test-key", "yt-connector-secret"):
        headers = {**base_headers, "X-API-Key": key}
        init = full_api.post(
            "/mcp",
            headers=headers,
            json=rpc("initialize", protocolVersion="2025-11-25", capabilities={}, clientInfo={"name": "test", "version": "1"}),
        )
        assert init.status_code == 200
        assert "tools" in init.json()["result"]["capabilities"]

    headers = {**base_headers, "X-API-Key": "yt-connector-secret"}
    tools = full_api.post("/mcp", headers=headers, json=rpc("tools/list")).json()["result"]["tools"]
    expected_tools = {
        "youtube_search",
        "youtube_video",
        "youtube_videos",
        "youtube_transcript",
        "youtube_languages",
        "youtube_channel",
        "youtube_playlist",
        "youtube_comments",
    }
    assert {t["name"] for t in tools} == expected_tools
    assert all(t["annotations"]["readOnlyHint"] is True for t in tools)

    def call_tool(name: str, **arguments):
        resp = full_api.post("/mcp", headers=headers, json=rpc("tools/call", name=name, arguments=arguments))
        assert resp.status_code == 200, resp.text
        return resp.json()["result"]

    r_search = call_tool("youtube_search", q="test")
    assert not r_search.get("isError") and r_search["structuredContent"]["items"][0]["id"] == VID1

    r_video = call_tool("youtube_video", video=VID1)
    assert not r_video.get("isError") and r_video["structuredContent"]["chapters"][0]["title"] == "Start"

    r_videos = call_tool("youtube_videos", video_ids=[VID1, VID2])
    assert not r_videos.get("isError") and [i["id"] for i in r_videos["structuredContent"]["items"]] == [VID1, VID2]

    r_transcript = call_tool("youtube_transcript", video=VID1, q="neurones", context_segments=1)
    assert not r_transcript.get("isError") and r_transcript["structuredContent"]["match_count"] == 1

    r_langs = call_tool("youtube_languages", video=VID1)
    assert not r_langs.get("isError") and r_langs["structuredContent"]["languages"][0]["code"] == "fr"

    r_chan = call_tool("youtube_channel", channel="UCYO_jab_esuFRV4b17AJtAw")
    assert not r_chan.get("isError") and r_chan["structuredContent"]["channel"]["title"] == "3Blue1Brown"

    r_pl = call_tool("youtube_playlist", playlist="PLZHQObOWTQDNU6R1_67000Dx_ZCJB-3pi")
    assert not r_pl.get("isError") and r_pl["structuredContent"]["playlist"]["title"] == "My Playlist"

    r_comm = call_tool("youtube_comments", video=VID1, limit=5)
    assert not r_comm.get("isError") and r_comm["structuredContent"]["comments"][0]["author"] == "@viewer"

    # Bad video ID surfaces as an MCP tool error rather than HTTP 500
    r_err = call_tool("youtube_video", video="not-valid")
    assert r_err.get("isError") is True


def test_optional_rate_limit_enforced_when_configured(full_api):
    main.settings.rate_limit = 2
    main._rate_window.clear()
    assert full_api.get("/languages", params={"video": VID1}).status_code == 200
    assert full_api.get("/languages", params={"video": VID1}).status_code == 200
    assert full_api.get("/languages", params={"video": VID1}).status_code == 429
    # MCP shares the same optional rate limit
    resp = full_api.post(
        "/mcp",
        headers={"Accept": "application/json, text/event-stream", "X-API-Key": "test-key"},
        json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
    )
    assert resp.status_code == 429
