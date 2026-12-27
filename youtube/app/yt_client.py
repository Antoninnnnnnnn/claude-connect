import json
import logging
import threading
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, TypeVar

import requests
from youtube_transcript_api import (
    AgeRestricted,
    CouldNotRetrieveTranscript,
    FailedToCreateConsentCookie,
    InvalidVideoId,
    IpBlocked,
    PoTokenRequired,
    RequestBlocked,
    TranscriptsDisabled,
    VideoUnavailable,
    VideoUnplayable,
    YouTubeDataUnparsable,
    YouTubeRequestFailed,
)

from app import innertube
from app.config import Settings
from app.formatting import search_snippets
from app.light import full_api_factory, light_api_factory
from app.proxy_pool import ProxyPool, line_label
from app.traffic_log import log_traffic
from app.video_id import InvalidVideo, parse_video_id, watch_url


logger = logging.getLogger(__name__)

OEMBED_URL = "https://www.youtube.com/oembed"
# youtube.com's own headers: innertube answers a bare python-requests UA differently.
WEB_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0 Safari/537.36",
    "Origin": "https://www.youtube.com",
}

T = TypeVar("T")


class InnertubeBlocked(Exception):
    """innertube answered 429/403 or LOGIN_REQUIRED bot check: this egress IP is flagged."""


# A new exit IP can fix these: YouTube flagged the IP, or the proxy itself failed.
RETRYABLE = (
    RequestBlocked,
    YouTubeRequestFailed,
    YouTubeDataUnparsable,
    FailedToCreateConsentCookie,
    InnertubeBlocked,
    requests.RequestException,
)


class YouTubeError(RuntimeError):
    """Upstream failure mapped to a short message the agent can act on.

    The library's own messages run several paragraphs with GitHub referral links:
    pure context noise for an LLM, so they never reach the response.
    """

    def __init__(self, status: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status = status
        self.code = code
        self.extra = extra


def _classify_url(url: str) -> str:
    if "/youtubei/v1/search" in url:
        return "search"
    if "/youtubei/v1/player" in url:
        return "player"
    if "/youtubei/v1/browse" in url:
        return "browse"
    if "/youtubei/v1/next" in url:
        return "next"
    if "/navigation/resolve_url" in url:
        return "resolve"
    if "/api/timedtext" in url:
        return "captions"
    if "/oembed" in url:
        return "oembed"
    if "/watch" in url:
        return "watch"
    return "other"


def _consume_wire(response: requests.Response) -> tuple[int, str | None]:
    """Read raw (compressed) bytes from a streamed Response and populate `response._content`."""
    enc = response.headers.get("content-encoding")
    raw_stream = getattr(response, "raw", None)
    if raw_stream is None or not hasattr(raw_stream, "read"):
        return len(response.content or b""), enc
    wire = raw_stream.read(decode_content=False)
    wire_len = len(wire)
    if enc == "gzip":
        try:
            body = zlib.decompress(wire, 16 + zlib.MAX_WBITS)
        except zlib.error:
            body = wire
    elif enc == "deflate":
        try:
            body = zlib.decompress(wire)
        except zlib.error:
            try:
                body = zlib.decompress(wire, -zlib.MAX_WBITS)
            except zlib.error:
                body = wire
    else:
        body = wire
    response._content = body
    response._content_consumed = True
    return wire_len, enc


class TimeoutSession(requests.Session):
    """requests.Session with a default timeout, exact wire-byte accounting, and optional
    direct caption downloads.

    One attempt makes 2-4 requests (innertube, captions, oEmbed), so a per-request
    timeout alone does not bound the call. `deadline` (monotonic) caps every request
    to the time left for the whole call.
    """

    def __init__(
        self,
        timeout: float,
        deadline: float | None = None,
        *,
        on_response: Callable[[str, int | str, int, str | None, str, float], None] | None = None,
        route_label: str = "direct",
        direct_captions: bool = False,
        on_direct_captions_block: Callable[[], None] | None = None,
    ):
        super().__init__()
        self._timeout = timeout
        self._deadline = deadline
        self._on_response = on_response
        self._route_label = route_label
        self._direct_captions = direct_captions
        self._on_direct_captions_block = on_direct_captions_block

    def _try_direct_caption(self, url: str, timeout: float, kwargs: dict[str, Any]) -> requests.Response | None:
        """Fetch timedtext XML directly (0 proxy bytes); return None to fall back to proxy."""
        started = time.monotonic()
        direct = requests.Session()
        direct.trust_env = False
        try:
            headers = dict(self.headers)
            if kwargs.get("headers"):
                headers.update(kwargs["headers"])
            resp = direct.get(url, headers=headers, params=kwargs.get("params"), timeout=timeout, stream=True)
            wire_len, enc = _consume_wire(resp)
            elapsed = (time.monotonic() - started) * 1000
            if self._on_response is not None:
                self._on_response("captions", resp.status_code, wire_len, enc, "direct", elapsed)
            body = resp.content or b""
            is_html = body.lstrip()[:64].lower().startswith((b"<!doctype html", b"<html"))
            if resp.status_code == 200 and body and not is_html:
                return resp
            if resp.status_code in (403, 429) or is_html:
                if self._on_direct_captions_block is not None:
                    self._on_direct_captions_block()
            return None
        except requests.RequestException:
            if self._on_response is not None:
                self._on_response("captions", "error", 0, None, "direct", (time.monotonic() - started) * 1000)
            return None
        finally:
            direct.close()

    def request(self, method, url, **kwargs):  # type: ignore[override]
        timeout = kwargs.get("timeout") or self._timeout
        if self._deadline is not None:
            remaining = self._deadline - time.monotonic()
            if remaining <= 0:
                raise requests.Timeout("call deadline exceeded")
            timeout = min(timeout, remaining)
        kwargs["timeout"] = timeout

        url_str = str(url)
        if self._direct_captions and str(method).upper() == "GET" and self.proxies and "/api/timedtext" in url_str:
            direct_resp = self._try_direct_caption(url_str, timeout, kwargs)
            if direct_resp is not None:
                return direct_resp

        if self._on_response is None:
            return super().request(method, url, **kwargs)

        kind = _classify_url(url_str)
        via = self._route_label if self.proxies else "direct"
        started = time.monotonic()
        want_stream = "stream" not in kwargs
        if want_stream:
            kwargs["stream"] = True
        try:
            response = super().request(method, url, **kwargs)
        except Exception:
            self._on_response(kind, "error", 0, None, via, (time.monotonic() - started) * 1000)
            raise
        if response is None:
            return response
        if want_stream and isinstance(response, requests.Response):
            wire_len, enc = _consume_wire(response)
        else:
            wire_len = len(getattr(response, "content", b"") or b"")
            enc = getattr(response, "headers", {}).get("content-encoding")
        self._on_response(kind, getattr(response, "status_code", "?"), wire_len, enc, via, (time.monotonic() - started) * 1000)
        return response


def track_info(transcript: Any) -> dict[str, Any]:
    return {
        "code": transcript.language_code,
        "name": transcript.language,
        "generated": bool(transcript.is_generated),
    }


def base_language(code: str) -> str:
    return code.split("-", 1)[0].lower()


def pick_track(tracks: list[dict[str, Any]], languages: list[str], strict: bool) -> tuple[int | None, bool]:
    """Choose the track to fetch among `track_info` dicts. Returns (index, fallback_used).

    For each requested language, in order: exact code before regional variant
    (`fr` matches `fr-FR`, `pt` matches `pt-BR`), manual before auto-generated.
    Without `strict`, a video with none of the requested languages still returns
    something: its auto-generated track first, since ASR follows the spoken
    language while manual tracks are often third-party translations.
    """
    for wanted in languages:
        wanted_lower = wanted.lower()
        matches = [index for index, track in enumerate(tracks) if base_language(track["code"]) == base_language(wanted_lower)]
        if matches:
            matches.sort(key=lambda index: (tracks[index]["code"].lower() != wanted_lower, tracks[index]["generated"]))
            return matches[0], False
    if strict or not tracks:
        return None, False
    generated = [index for index, track in enumerate(tracks) if track["generated"]]
    return (generated or [0])[0], True


def language_miss(tracks: list[dict[str, Any]], wanted: list[str]) -> "YouTubeError":
    if not tracks:
        return YouTubeError(404, "no_transcripts", "This video has no subtitles.")
    return YouTubeError(
        404,
        "language_not_found",
        f"No subtitles in {','.join(wanted)}. Retry with one of available_languages.",
        available_languages=tracks,
    )


def _endpoint_scope(endpoint: str) -> str:
    if endpoint == "player":
        return "player"
    if endpoint == "search":
        return "search"
    return "browse"


class YouTubeClient:
    def __init__(self, settings: Settings, api_factory: Callable[[requests.Session, str | None], Any] | None = None):
        self.settings = settings
        self._api_factory = api_factory or (light_api_factory if settings.yt_light_mode else full_api_factory)
        self._lock = threading.Lock()
        # Pacing gets its own lock so a cache hit never queues behind a throttle sleep.
        self._throttle_lock = threading.Lock()
        self._last_request = 0.0
        self._pool = ProxyPool(settings.proxy_urls(), rest=settings.yt_proxy_rest)
        self._direct_cooldown_until: dict[str, float] = {}
        self._cache: dict[Any, tuple[float, Any]] = {}
        self._browse_cache: dict[Any, tuple[float, Any]] = {}
        self._video_cache: dict[Any, tuple[float, Any]] = {}
        self._traffic: dict[str, int] = {
            "requests": 0,
            "proxy_requests": 0,
            "direct_requests": 0,
            "wire_bytes": 0,
            "proxy_wire_bytes": 0,
            "cache_hits": 0,
        }

    # ------------------------------------------------------------------ public

    def stats(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._lock:
            cooled = sorted(scope for scope, until in self._direct_cooldown_until.items() if until > now)
            traffic = dict(self._traffic)
        return {
            "proxy_pool": self._pool.stats(),
            "traffic": traffic,
            "direct_cooldown": cooled,
        }

    def languages(self, video_id: str) -> dict[str, Any]:
        cached = self._cached(("languages", video_id), kind="player")
        if cached is not None:
            return {"video_id": video_id, "cached": True, **cached}

        def work(api: Any, session: requests.Session) -> dict[str, Any]:
            return {"languages": [track_info(track) for track in api.list(video_id)]}

        data = self._with_retries(video_id, work)
        self._store(("languages", video_id), data)
        return {"video_id": video_id, "cached": False, **data}

    def transcript(
        self,
        video_id: str,
        *,
        languages: list[str] | None,
        strict: bool = False,
        q: str | None = None,
        context_segments: int = 1,
    ) -> dict[str, Any]:
        """Fetch one transcript as plain snippet dicts, plus what describes it.

        The cache is keyed on the resolved track, not on the requested languages:
        `lang=fr,en` and `lang=en` landing on the same English track share one entry,
        and a page request that forgets `lang` still hits it once the track list is
        known. Only plain data is cached: library objects hold the requests session.
        """
        wanted = languages or self.settings.default_languages()
        listed = self._cached(("languages", video_id))
        if listed is not None:
            tracks = listed["languages"]
            index, fallback = pick_track(tracks, wanted, strict)
            if index is None:
                raise language_miss(tracks, wanted)
            cached = self._cached(self._transcript_key(video_id, tracks[index]), kind="captions")
            if cached is not None:
                result = {**cached, "fallback": fallback, "available_languages": tracks, "cached": True}
                if q is not None and q.strip():
                    result.update(search_snippets(result["snippets"], q, context_segments=context_segments))
                return result

        def work(api: Any, session: requests.Session) -> dict[str, Any]:
            found = list(api.list(video_id))
            tracks = [track_info(track) for track in found]
            self._store(("languages", video_id), {"languages": tracks})
            index, fallback = pick_track(tracks, wanted, strict)
            if index is None:
                raise language_miss(tracks, wanted)
            track = found[index]
            fetched = track.fetch()
            data: dict[str, Any] = {
                "video_id": video_id,
                "url": watch_url(video_id),
                "language_code": track.language_code,
                "language": track.language,
                "is_generated": bool(track.is_generated),
                "snippets": [
                    {"start": float(snippet.start), "duration": float(snippet.duration), "text": snippet.text}
                    for snippet in fetched.snippets
                ],
            }
            details = getattr(api, "details", None) or {}
            if details.get("title"):
                data["title"] = details["title"]
                data["channel"] = details.get("author")
            elif self.settings.yt_fetch_title:
                data.update(self._oembed(session, video_id))
            try:
                data["length_seconds"] = float(details["lengthSeconds"])
            except (KeyError, TypeError, ValueError):
                pass
            logger.info("Transcript %s served via %s path", video_id, getattr(api, "path", None) or "full")
            self._store(self._transcript_key(video_id, tracks[index]), data)
            return {**data, "fallback": fallback, "available_languages": tracks}

        result = {**self._with_retries(video_id, work), "cached": False}
        if q is not None and q.strip():
            result.update(search_snippets(result["snippets"], q, context_segments=context_segments))
        return result

    @staticmethod
    def _transcript_key(video_id: str, track: dict[str, Any]) -> tuple[Any, ...]:
        return ("transcript", video_id, track["code"], track["generated"])

    def search(
        self,
        query: str,
        *,
        type: str | None,
        duration: str | None,
        upload: str | None,
        sort: str | None,
        limit: int,
        cursor: str | None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"query": query}
        params = innertube.search_params(type=type, duration=duration, upload=upload, sort=sort)
        if params:
            body["params"] = params
        return self._paged(
            "search",
            lambda: self._innertube_masked("search", body, f"search {query!r}", innertube.SEARCH_FIELD_MASK),
            limit,
            cursor,
            field_mask=innertube.SEARCH_FIELD_MASK,
        )

    def channel(self, channel: str, *, tab: str, sort: str, limit: int, cursor: str | None) -> dict[str, Any]:
        """A channel tab's items, plus the channel header on the first page.

        A non-default sort is a second request: YouTube only exposes it as the
        continuation token of a chip on the tab's first page.
        """
        channel_id = self._resolve_channel(channel)
        info: dict[str, Any] = {}

        def first() -> dict[str, Any]:
            payload = self._innertube(
                "browse", {"browseId": channel_id, "params": innertube.CHANNEL_TABS[tab]}, f"channel {channel_id}"
            )
            parsed = innertube.parse_channel_info(payload)
            if parsed is None:
                raise YouTubeError(404, "channel_not_found", "This channel does not exist.")
            info.update(parsed)
            if sort == "latest":
                return payload
            chips = innertube.sort_chip_tokens(payload)
            index = innertube.CHANNEL_SORTS[sort]
            if index >= len(chips):
                raise YouTubeError(422, "sort_unavailable", f"This tab offers no '{sort}' sort.")
            return self._innertube("browse", {"continuation": chips[index]}, f"channel {channel_id} {sort}")

        data = self._paged("browse", first, limit, cursor)
        for item in data["items"]:
            # A channel's own page leaves out who uploaded: it is the channel.
            if item["type"] in ("video", "short") and "channel_id" not in item:
                item["channel_id"] = channel_id
        if cursor is None:
            data = {"channel": info, **data}
        return data

    def playlist(self, playlist_id: str, *, limit: int, cursor: str | None) -> dict[str, Any]:
        info: dict[str, Any] = {}

        def first() -> dict[str, Any]:
            try:
                payload = self._innertube("browse", {"browseId": f"VL{playlist_id}"}, f"playlist {playlist_id}")
            except YouTubeError as exc:
                # YouTube answers an unknown playlist ID with a bare HTTP 400.
                if exc.code in ("upstream_rejected", "not_found"):
                    raise YouTubeError(404, "playlist_not_found", "This playlist does not exist or is private.") from exc
                raise
            parsed = innertube.parse_playlist_info(payload, playlist_id)
            if parsed is None:
                raise YouTubeError(404, "playlist_not_found", "This playlist does not exist or is private.")
            info.update(parsed)
            return payload

        data = self._paged("browse", first, limit, cursor)
        if cursor is None:
            data = {"playlist": info, **data}
        return data

    def video(self, video_id: str) -> dict[str, Any]:
        payload = self._innertube(
            "player",
            {"videoId": video_id},
            f"video {video_id}",
            headers={"X-Goog-FieldMask": innertube.VIDEO_FIELD_MASK},
        )
        data = innertube.parse_video(payload)
        if data is None:
            raise YouTubeError(404, "video_unavailable", "Video unavailable (deleted, private or wrong ID).")
        return data

    def videos(self, video_ids: list[str], *, max_workers: int = 4) -> dict[str, Any]:
        """Fetch up to 20 videos in parallel with bounded concurrency, preserving requested order."""
        if len(video_ids) > 20:
            raise YouTubeError(422, "too_many_videos", "At most 20 video IDs are allowed per request.")

        unique_ids: list[str] = []
        seen: set[str] = set()
        errors: dict[str, dict[str, str]] = {}

        for raw in video_ids:
            try:
                vid = parse_video_id(raw)
            except InvalidVideo as exc:
                errors[raw] = {"error_code": "invalid_video_id", "error": str(exc)}
                continue
            if vid not in seen:
                seen.add(vid)
                unique_ids.append(vid)

        if not unique_ids:
            return {"items": [], "count": 0, "errors": errors}

        results: dict[str, dict[str, Any]] = {}
        workers = max(1, min(int(max_workers), len(unique_ids), 8))

        def fetch_one(vid: str) -> tuple[str, dict[str, Any] | None, dict[str, str] | None]:
            try:
                return vid, self.video(vid), None
            except YouTubeError as exc:
                return vid, None, {"error_code": exc.code, "error": str(exc)}
            except Exception as exc:  # noqa: BLE001
                mapped = map_error(exc)
                return vid, None, {"error_code": mapped.code, "error": str(mapped)}

        if workers == 1:
            outcomes = [fetch_one(vid) for vid in unique_ids]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                outcomes = list(pool.map(fetch_one, unique_ids))

        for vid, data, err in outcomes:
            if data is not None:
                results[vid] = data
            elif err is not None:
                errors[vid] = err

        items = [results[vid] for vid in unique_ids if vid in results]
        return {"items": items, "count": len(items), "errors": errors}

    def comments(self, video_id: str, *, limit: int = 20, sort: str = "top") -> dict[str, Any]:
        """Fetch top or newest comments for a video via InnerTube /youtubei/v1/next."""
        if sort not in ("top", "newest"):
            raise YouTubeError(422, "invalid_sort", "sort must be 'top' or 'newest'.")
        target_limit = max(1, min(100, int(limit)))
        cache_key = ("comments", video_id, sort, target_limit)
        cached = self._cached(cache_key, browse=True, kind="next")
        if cached is not None:
            return {**cached, "comments": list(cached["comments"])}

        initial = self._innertube("next", {"videoId": video_id}, f"comments {video_id}")
        initial_sort_tokens = innertube.parse_comments_sort_tokens(initial)
        token = innertube.parse_comments_continuation(initial, sort=sort)
        if not token:
            empty = {"video_id": video_id, "count": 0, "comments": []}
            self._store(cache_key, empty, browse=True)
            return {**empty, "comments": []}

        collected: list[dict[str, Any]] = []
        pages_left = max(1, self.settings.yt_max_pages)
        switched_sort = sort in initial_sort_tokens

        while token and len(collected) < target_limit and pages_left > 0:
            payload = self._innertube("next", {"continuation": token}, f"comments {video_id} page")
            pages_left -= 1
            if sort == "newest" and not switched_sort:
                switched_sort = True
                page_sorts = innertube.parse_comments_sort_tokens(payload)
                newest_token = page_sorts.get("newest")
                if newest_token and newest_token != token:
                    token = newest_token
                    pages_left = max(1, pages_left)
                    continue
            page_comments, next_token = innertube.parse_comments(payload)
            room = target_limit - len(collected)
            collected.extend(page_comments[:room])
            token = next_token

        result = {"video_id": video_id, "count": len(collected), "comments": collected}
        self._store(cache_key, result, browse=True)
        return {**result, "comments": list(collected)}

    def _resolve_channel(self, channel: str) -> str:
        kind, value = innertube.parse_channel_ref(channel)
        if kind == "id":
            return value
        try:
            payload = self._innertube_masked(
                "navigation/resolve_url", {"url": value}, f"resolve {value}", innertube.RESOLVE_FIELD_MASK
            )
        except YouTubeError as exc:
            if exc.code in ("not_found", "upstream_rejected"):
                raise YouTubeError(404, "channel_not_found", f"No channel at {value}.") from exc
            raise
        browse_id = (payload.get("endpoint") or {}).get("browseEndpoint", {}).get("browseId")
        if not isinstance(browse_id, str) or not browse_id.startswith("UC"):
            raise YouTubeError(404, "channel_not_found", f"No channel at {value}.")
        return browse_id

    def _innertube_masked(
        self,
        endpoint: str,
        body: dict[str, Any],
        label: str,
        field_mask: str | None,
    ) -> dict[str, Any]:
        if not field_mask:
            return self._innertube(endpoint, body, label)
        try:
            return self._innertube(endpoint, body, label, headers={"X-Goog-FieldMask": field_mask})
        except YouTubeError as exc:
            if exc.code != "upstream_rejected":
                raise
            logger.warning("FieldMask rejected for %s, falling back to unmasked response", label)
            return self._innertube(endpoint, body, label)

    def _paged(
        self,
        endpoint: str,
        first: Callable[[], dict[str, Any]],
        limit: int,
        cursor: str | None,
        *,
        field_mask: str | None = None,
    ) -> dict[str, Any]:
        """Collect at least `limit` items across upstream pages, then cut exactly.

        The cursor names the upstream page and how many of its items were served, so a
        cut in the middle of a page loses nothing: the next call re-reads that page
        (a cache hit) and skips ahead. The first page is `first()`, rebuilt from the
        caller's own parameters, which is why they must repeat them with `next`.
        """
        token, offset = innertube.decode_cursor(cursor) if cursor else (None, 0)
        items: list[dict[str, Any]] = []
        next_cursor: str | None = None
        for _ in range(max(1, self.settings.yt_max_pages)):
            if token:
                payload = self._innertube_masked(endpoint, {"continuation": token}, "page", field_mask)
            else:
                payload = first()
            page, page_next = innertube.parse_items(payload)
            remaining = page[offset:]
            room = limit - len(items)
            if len(remaining) > room:
                items.extend(remaining[:room])
                next_cursor = innertube.encode_cursor(token, offset + room)
                break
            items.extend(remaining)
            if not page_next:
                next_cursor = None
                break
            token, offset = page_next, 0
            next_cursor = innertube.encode_cursor(token, 0)
            if len(items) >= limit:
                break
        return {"items": items, "count": len(items), "next": next_cursor}

    # ---------------------------------------------------------------- upstream

    def _direct_allowed(self, scope: str) -> bool:
        with self._lock:
            return time.monotonic() >= self._direct_cooldown_until.get(scope, 0.0)

    def _cool_direct(self, scope: str) -> None:
        cooldown = float(self.settings.yt_direct_cooldown)
        if cooldown <= 0:
            return
        with self._lock:
            self._direct_cooldown_until[scope] = time.monotonic() + cooldown

    def _record_traffic(
        self,
        kind: str,
        status: int | str,
        wire_bytes: int,
        enc: str | None,
        via: str,
        elapsed_ms: float,
    ) -> None:
        with self._lock:
            self._traffic["requests"] += 1
            self._traffic["wire_bytes"] += wire_bytes
            if via == "direct":
                self._traffic["direct_requests"] += 1
            else:
                self._traffic["proxy_requests"] += 1
                self._traffic["proxy_wire_bytes"] += wire_bytes
        if self.settings.yt_traffic_log:
            log_traffic("youtube", kind, status, wire_bytes, enc=enc, via=via, ms=elapsed_ms)

    def _with_retries(self, video_id: str, work: Callable[[Any, requests.Session], dict[str, Any]]) -> dict[str, Any]:
        """Transcript attempts: a fresh YouTubeTranscriptApi per attempt is required, not
        just convenient: the library is not thread-safe, and endpoints run in the anyio
        thread pool."""
        return self._attempts(
            video_id,
            lambda session, route: work(self._api_factory(session, route), session),
            scope="player",
        )

    def _plan_slots(self, scope: str) -> list[str]:
        """Attempt kinds in order: 'direct' or 'proxy'."""
        if not self._pool:
            return ["direct"]
        proxy_attempts = ["proxy"] * max(1, self.settings.yt_max_retries)
        if self.settings.yt_direct_first and self._direct_allowed(scope):
            return ["direct", *proxy_attempts]
        if self.settings.yt_allow_direct_fallback and not self.settings.yt_direct_first:
            return [*proxy_attempts, "direct"]
        return proxy_attempts

    def _attempts(self, label: str, work: Callable[[requests.Session, str | None], T], *, scope: str = "all") -> T:
        """Run `work` on a fresh session per attempt, moving egress on block."""
        slots = self._plan_slots(scope)
        deadline = time.monotonic() + max(1.0, float(self.settings.yt_deadline))
        last_error: Exception | None = None
        tried_proxies: set[str] = set()
        for attempt, slot in enumerate(slots, start=1):
            if time.monotonic() >= deadline:
                break
            if slot == "direct":
                route: str | None = None
            else:
                route = self._pool.pick(scope=scope, exclude=tried_proxies)
                if route is not None:
                    tried_proxies.add(route)
            self._throttle()
            session = TimeoutSession(
                self.settings.yt_timeout,
                deadline,
                on_response=self._record_traffic,
                route_label=line_label(route),
                direct_captions=bool(route and self.settings.yt_direct_captions and self._direct_allowed("captions")),
                on_direct_captions_block=lambda: self._cool_direct("captions"),
            )
            try:
                result = work(session, route)
                if route is not None:
                    self._pool.ok(route, scope=scope)
                return result
            except YouTubeError:
                raise
            except RETRYABLE as exc:
                last_error = exc
                if route is None:
                    self._cool_direct(scope)
                else:
                    rest_scope = self._rest_scope_for(exc, scope)
                    self._pool.rest(route, scope=rest_scope)
                logger.warning(
                    "YouTube attempt %d/%d for %s via %s failed: %s",
                    attempt,
                    len(slots),
                    label,
                    line_label(route),
                    type(exc).__name__,
                )
            except CouldNotRetrieveTranscript as exc:
                raise map_error(exc) from exc
            finally:
                session.close()
        raise map_error(last_error) from last_error

    @staticmethod
    def _rest_scope_for(exc: Exception, scope: str) -> str:
        """Bot checks on /player (LOGIN_REQUIRED) only taint `player`; 403/429/network taint all scopes."""
        if scope == "player":
            if isinstance(exc, InnertubeBlocked) and "LOGIN_REQUIRED" in str(exc):
                return "player"
            if isinstance(exc, RequestBlocked) and not isinstance(exc, IpBlocked):
                return "player"
        return "all"

    def _innertube(
        self,
        endpoint: str,
        body: dict[str, Any],
        label: str,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """POST one innertube WEB call, cached briefly on its exact body (longer for /player)."""
        scope = _endpoint_scope(endpoint)
        is_video = endpoint == "player"
        key = ("innertube", endpoint, json.dumps(body, sort_keys=True), json.dumps(headers or {}, sort_keys=True))
        cached = self._cached(key, browse=not is_video, video=is_video, kind=scope)
        if cached is not None:
            return cached
        context = innertube.web_context(self.settings.yt_web_client_version, self.settings.yt_hl, self.settings.yt_gl)

        def work(session: requests.Session, route: str | None) -> dict[str, Any]:
            if route:
                session.proxies = {"http": route, "https": route}
            response = session.post(
                f"{innertube.INNERTUBE_URL}/{endpoint}",
                params={"prettyPrint": "false"},
                json={"context": context, **body},
                headers={**WEB_HEADERS, "Accept-Language": f"{self.settings.yt_hl},en;q=0.8", **(headers or {})},
            )
            status = response.status_code
            if status in (403, 429):
                raise InnertubeBlocked(f"HTTP {status}")
            if status >= 500:
                raise requests.HTTPError(f"{status} Server Error")
            if status == 404:
                raise YouTubeError(404, "not_found", "Not found on YouTube.")
            if status >= 400:
                # Same answer from any IP: a bad argument, or a client version YouTube dropped.
                raise YouTubeError(
                    502,
                    "upstream_rejected",
                    f"YouTube rejected the request (HTTP {status}). If every call fails this way, bump YT_WEB_CLIENT_VERSION.",
                )
            try:
                payload = response.json()
            except ValueError as exc:
                raise requests.HTTPError("innertube answer is not JSON") from exc
            if not isinstance(payload, dict):
                raise requests.HTTPError("innertube answer is not an object")
            if endpoint == "player" and innertube.is_bot_block(payload):
                raise InnertubeBlocked("LOGIN_REQUIRED")
            return payload

        payload = self._attempts(label, work, scope=scope)
        self._store(key, payload, browse=not is_video, video=is_video)
        return payload

    def _oembed(self, session: requests.Session, video_id: str) -> dict[str, Any]:
        """Best effort: a failed title lookup must never fail the transcript."""
        try:
            response = session.get(OEMBED_URL, params={"url": watch_url(video_id), "format": "json"})
            if response.status_code != 200:
                return {}
            payload = response.json()
            return {"title": payload.get("title"), "channel": payload.get("author_name")}
        except Exception as exc:  # noqa: BLE001
            logger.info("oEmbed lookup failed for %s: %s", video_id, exc)
            return {}

    def _throttle(self) -> None:
        interval = max(0.0, float(self.settings.yt_min_interval))
        if interval <= 0:
            return
        with self._throttle_lock:
            wait = self._last_request + interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._last_request = time.monotonic()

    # ------------------------------------------------------------------- cache

    def _cache_for(self, browse: bool = False, *, video: bool = False) -> tuple[dict[Any, tuple[float, Any]], float, int]:
        if video:
            return self._video_cache, float(self.settings.yt_video_cache_ttl), int(self.settings.yt_browse_cache_max_entries)
        if browse:
            return self._browse_cache, float(self.settings.yt_browse_cache_ttl), int(self.settings.yt_browse_cache_max_entries)
        return self._cache, float(self.settings.yt_cache_ttl), int(self.settings.yt_cache_max_entries)

    def _cached(self, key: Any, browse: bool = False, *, video: bool = False, kind: str | None = None) -> Any | None:
        cache, ttl, _ = self._cache_for(browse, video=video)
        if ttl <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            entry = cache.get(key)
            if not entry:
                return None
            stored_at, data = entry
            if now - stored_at > ttl:
                cache.pop(key, None)
                return None
            if kind is not None:
                self._traffic["cache_hits"] += 1
        if kind is not None and self.settings.yt_traffic_log:
            log_traffic("youtube", kind, "cache", 0)
        return data

    def _store(self, key: Any, data: Any, browse: bool = False, *, video: bool = False) -> None:
        cache, ttl, max_entries = self._cache_for(browse, video=video)
        if ttl <= 0:
            return
        max_entries = max(1, max_entries)
        with self._lock:
            cache[key] = (time.monotonic(), data)
            while len(cache) > max_entries:
                oldest = min(cache, key=lambda item: cache[item][0])
                cache.pop(oldest, None)


def map_error(exc: Exception | None) -> YouTubeError:
    if isinstance(exc, YouTubeError):
        return exc
    if isinstance(exc, InvalidVideoId):
        return YouTubeError(422, "invalid_video_id", "Invalid video ID: pass an 11-character ID or a YouTube URL.")
    if isinstance(exc, VideoUnavailable):
        return YouTubeError(404, "video_unavailable", "Video unavailable (deleted, private or wrong ID).")
    if isinstance(exc, TranscriptsDisabled):
        return YouTubeError(404, "no_transcripts", "Subtitles are disabled or absent for this video.")
    if isinstance(exc, AgeRestricted):
        return YouTubeError(422, "age_restricted", "Age-restricted video: subtitles need a signed-in account.")
    if isinstance(exc, VideoUnplayable):
        reason = getattr(exc, "reason", None) or "unplayable"
        return YouTubeError(422, "video_unplayable", f"Video unplayable: {reason}.")
    if isinstance(exc, PoTokenRequired):
        return YouTubeError(502, "po_token_required", "YouTube requires a PO token for this track: not retrievable for now.")
    if isinstance(exc, (RequestBlocked, InnertubeBlocked)):
        return YouTubeError(502, "blocked", "YouTube blocked every egress IP tried. Retry later.")
    if isinstance(exc, requests.RequestException):
        return YouTubeError(502, "network_error", f"Could not reach YouTube: {type(exc).__name__}.")
    return YouTubeError(502, "upstream_error", "YouTube request failed. Retry later.")
