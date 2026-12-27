import ipaddress
import json
import logging
import math
import random
import re
import socket
import statistics
import threading
import time
import unicodedata
import uuid
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait as futures_wait
from typing import Any, Callable, TypeVar
from urllib.parse import parse_qsl, unquote_plus, urlencode, urlparse, urlunparse

from curl_cffi import requests

from app.config import Settings
from app.proxy_pool import ProxyPool, line_label
from app.traffic_log import log_traffic
from app.models import PriceStats, SearchResult

try:
    import lbc
    from lbc.utils import build_search_payload_with_url
except Exception:  # pragma: no cover - the service can still run with numeric categories.
    lbc = None
    build_search_payload_with_url = None


logger = logging.getLogger(__name__)

LEBONCOIN_HOST = "https://www.leboncoin.fr"
LBC_API_HOST = "https://api.leboncoin.fr"
SEARCH_ENDPOINT = f"{LBC_API_HOST}/finder/search"
AD_ENDPOINT = f"{LBC_API_HOST}/api/adfinder/v1/classified/{{ad_id}}"
FRONTEND_PAGE_SIZE = 35
_NEXT_DATA_RE = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)
# After a blocked API call the website pages answer instead; the API is not retried for this many seconds
# (backing off up to WEB_FALLBACK_MAX_SECONDS while the API stays blocked, probing with 1 call).
WEB_FALLBACK_SECONDS = 600
WEB_FALLBACK_MAX_SECONDS = 3600

CATEGORY_ALIASES = {
    "mode": "72",
    "fashion": "72",
    "vetements": "22",
    "vêtements": "22",
    "chaussures": "53",
    "sneakers": "53",
    "basket": "53",
    "baskets": "53",
    "accessoires": "47",
    "bagagerie": "47",
    "montres": "42",
    "bijoux": "42",
    "electronique": "14",
    "telephone": "17",
    "telephones": "17",
    "jeux_video": "84",
    "velos": "55",
    "velo": "55",
}

SORT_PARAMS = {
    "newest": {"sort": "time", "order": "desc"},
    "recent": {"sort": "time", "order": "desc"},
    "time_desc": {"sort": "time", "order": "desc"},
    "oldest": {"sort": "time", "order": "asc"},
    "time_asc": {"sort": "time", "order": "asc"},
    "price_low": {"sort": "price", "order": "asc"},
    "price_asc": {"sort": "price", "order": "asc"},
    "price_high": {"sort": "price", "order": "desc"},
    "price_desc": {"sort": "price", "order": "desc"},
    "relevance": {"sort": "relevance"},
}


class LeboncoinError(RuntimeError):
    pass


class LeboncoinNotFound(LeboncoinError):
    pass


class LeboncoinInvalid(LeboncoinError):
    """The caller sent a value we cannot map (unknown category/location): not retryable, HTTP 422."""


T = TypeVar("T")


class _InFlight:
    __slots__ = ("event", "result", "error")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.error: BaseException | None = None


class LeboncoinClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._lock = threading.Lock()
        # Pacing gets its own lock: `_lock` guards the caches and the shared session,
        # and a cache hit must not queue behind another request's throttle sleep.
        self._throttle_lock = threading.Lock()
        self._last_request = 0.0
        self._proxy_index = 0
        self._proxy_until = 0.0
        self._pool = ProxyPool(settings.proxy_urls(), min_gap=settings.lbc_proxy_line_gap,
                               rest=settings.lbc_proxy_rest, sticky_ttl=settings.lbc_proxy_sticky_ttl,
                               max_wait=settings.lbc_proxy_max_wait)
        self._gone: dict[str, float] = {}
        self._datadome_saved: dict[str | None, tuple[str, str, str]] = {}
        self._traffic = {
            "requests": 0,
            "wire_bytes": 0,
            "uncompressed": 0,
            "line_switches": 0,
            "web_json": 0,
            "cache_hits": 0,
            "hedged": 0,
            "deduped": 0,
        }
        self._next_data_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._ad_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._search_ad_summaries: dict[str, tuple[float, dict[str, Any]]] = {}
        self._dns_cache: dict[str, tuple[float, str]] = {}
        self._inflight: dict[str, _InFlight] = {}
        self._web_until = 0.0  # while in the future, searches and ads are read from the website pages
        self._web_strikes = 0
        self._next_build_id: str | None = None
        # One session (cookie jar + connection) per proxy line: cookies stay tied to the IP that minted them.
        self._sessions: dict[str | None, tuple[Any, float]] = {}
        # Separate warm browser sessions for www.leboncoin.fr: [session, created_at, is_warm, in_flight].
        self._web_sessions: dict[str | None, list[Any]] = {}

    def search(
        self,
        *,
        text: str | None = None,
        category: str | None = None,
        location: str | None = None,
        lat: float | None = None,
        lng: float | None = None,
        radius: int | None = None,
        price_min: float | None = None,
        price_max: float | None = None,
        owner_type: str | None = None,
        shippable: bool | None = None,
        urgent: bool | None = None,
        sort: str = "newest",
        page: int = 1,
        limit: int = 20,
        url: str | None = None,
        include_image: bool = False,
        include_images: bool = False,
        include_body: bool = False,
        include_owner: bool = False,
        include_attributes: bool = False,
        include_coordinates: bool = False,
        debug: bool = False,
        raw: bool = False,
    ) -> dict[str, Any]:
        limit = max(1, min(limit, FRONTEND_PAGE_SIZE * self.settings.lbc_max_pages_per_search))
        pages_to_fetch = max(1, min(math.ceil(limit / FRONTEND_PAGE_SIZE), self.settings.lbc_max_pages_per_search))

        ads: list[dict[str, Any]] = []
        failures: list[str] = []
        metadata: dict[str, Any] = {}
        source_pages: list[int] = []

        # One API "page" of `limit` ads spans `pages_to_fetch` upstream pages of 35. Without this
        # offset, page=2 re-read upstream pages 2..4 and overlapped page=1 (1..3) by two thirds.
        first_source_page = (page - 1) * pages_to_fetch + 1
        for page_number in range(first_source_page, first_source_page + pages_to_fetch):
            search_url = self._build_search_url(
                text=text,
                category=category,
                location=location,
                lat=lat,
                lng=lng,
                radius=radius,
                price_min=price_min,
                price_max=price_max,
                owner_type=owner_type,
                shippable=shippable,
                urgent=urgent,
                sort=sort,
                page=page_number,
                url=url,
            )
            try:
                page_size = max(1, min(limit - len(ads), FRONTEND_PAGE_SIZE))
                search_data = self._fetch_search_json(search_url, page_number, page_size)
                if not isinstance(search_data, dict):
                    raise LeboncoinError("Leboncoin API did not return search data")
                page_ads = search_data.get("ads") or []
                if not isinstance(page_ads, list):
                    raise LeboncoinError("Leboncoin searchData.ads is not a list")
                ads.extend(ad for ad in page_ads if isinstance(ad, dict))
                source_pages.append(page_number)
                if not metadata:
                    metadata = {
                        "total": search_data.get("total"),
                        "max_pages": self._request_max_pages(search_data.get("max_pages"), pages_to_fetch),
                    }
                    if debug:
                        metadata.update(
                            {
                                "source_pages": source_pages,
                                "total_all": search_data.get("total_all"),
                                "total_private": search_data.get("total_private"),
                                "total_pro": search_data.get("total_pro"),
                                "total_shippable": search_data.get("total_shippable"),
                            }
                        )
            except Exception as exc:
                failures.append(f"page {page_number}: {exc}")
                if page_number == first_source_page and not ads:
                    break

        if not ads and failures:
            raise LeboncoinError("; ".join(failures))

        items = [
            self._normalize_ad(
                ad,
                include_image=include_image,
                include_images=include_images,
                include_body=include_body,
                include_owner=include_owner,
                include_attributes=include_attributes,
                include_coordinates=include_coordinates,
                include_raw=raw,
            ).model_dump(exclude_none=True)
            for ad in ads[:limit]
        ]
        data = {
            "items": items,
            "pagination": {
                "page": page,
                "limit": limit,
                "returned": len(items),
                **metadata,
            },
        }
        if debug:
            data["source"] = "finder_api"
        if failures:
            data["failures"] = failures
        return data

    @staticmethod
    def _request_max_pages(upstream_max: Any, pages_to_fetch: int) -> Any:
        """Convert Leboncoin's count of 35-ad pages into pages of this API's `limit`."""
        if isinstance(upstream_max, int) and upstream_max > 0:
            return math.ceil(upstream_max / pages_to_fetch)
        return upstream_max

    def ad(
        self,
        ad_id: int | str,
        *,
        include_image: bool = False,
        include_images: bool = False,
        include_body: bool = True,
        include_owner: bool = False,
        include_attributes: bool = False,
        include_coordinates: bool = False,
        debug: bool = False,
        raw: bool = False,
    ) -> dict[str, Any]:
        clean_id = str(ad_id).strip()
        ad = self._fetch_ad_json(clean_id, include_body=include_body)
        if not isinstance(ad, dict):
            raise LeboncoinError(f"Unable to find ad {clean_id} in Leboncoin API data")
        normalized = self._normalize_ad(
            ad,
            include_image=include_image,
            include_images=include_images,
            include_body=include_body,
            include_owner=include_owner,
            include_attributes=include_attributes,
            include_coordinates=include_coordinates,
            include_raw=raw,
        ).model_dump(exclude_none=True)
        data: dict[str, Any] = {"item": normalized}
        if debug:
            data.update({"source": "finder_api", "details_available": True})
        return data

    def ads(
        self,
        ad_ids: list[int | str],
        *,
        max_workers: int = 4,
        include_image: bool = False,
        include_images: bool = False,
        include_body: bool = True,
        include_owner: bool = False,
        include_attributes: bool = False,
        include_coordinates: bool = False,
        debug: bool = False,
        raw: bool = False,
    ) -> dict[str, Any]:
        unique_ids = list(dict.fromkeys(str(ad_id).strip() for ad_id in ad_ids if str(ad_id).strip()))
        if not unique_ids:
            raise LeboncoinInvalid("At least one ad ID is required")
        if len(unique_ids) > 20:
            raise LeboncoinInvalid("At most 20 ad IDs are allowed per batch request")
        for cid in unique_ids:
            if not cid.isdigit() or int(cid) < 1:
                raise LeboncoinInvalid(f"Invalid ad ID: {cid}")

        fetched: dict[str, dict[str, Any]] = {}
        failed: dict[str, str] = {}

        def fetch_one(cid: str) -> tuple[str, dict[str, Any] | None, str | None]:
            try:
                res = self.ad(
                    cid,
                    include_image=include_image,
                    include_images=include_images,
                    include_body=include_body,
                    include_owner=include_owner,
                    include_attributes=include_attributes,
                    include_coordinates=include_coordinates,
                    debug=debug,
                    raw=raw,
                )
                return cid, res["item"], None
            except Exception as exc:
                return cid, None, str(exc)

        workers = max(1, min(int(max_workers), len(unique_ids), 8))
        if workers == 1:
            results = [fetch_one(cid) for cid in unique_ids]
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(fetch_one, unique_ids))

        for cid, item, err in results:
            if item is not None:
                fetched[cid] = item
            elif err is not None:
                failed[cid] = err

        items = [fetched[cid] for cid in unique_ids if cid in fetched]
        errors = {cid: failed[cid] for cid in unique_ids if cid in failed}
        return {"items": items, "errors": errors}

    def price_stats(self, **kwargs: Any) -> PriceStats:
        kwargs["limit"] = min(max(int(kwargs.get("limit") or 70), 1), FRONTEND_PAGE_SIZE * self.settings.lbc_max_pages_per_search)
        result = self.search(**kwargs)
        prices = sorted(item["price"] for item in result["items"] if item.get("price") is not None)
        total = result.get("pagination", {}).get("total")
        if len(prices) >= 2:
            quartiles = statistics.quantiles(prices, n=4, method="inclusive")
            p25, p75 = quartiles[0], quartiles[2]
        elif len(prices) == 1:
            p25 = p75 = prices[0]
        else:
            p25 = p75 = None
        return PriceStats(
            count=len(prices),
            min=prices[0] if prices else None,
            max=prices[-1] if prices else None,
            median=statistics.median(prices) if prices else None,
            mean=round(statistics.mean(prices), 2) if prices else None,
            p25=p25,
            p75=p75,
            total=total,
            sample_size=len(result["items"]),
            failures=result.get("failures") or [],
        )

    def warm(self) -> bool:
        """Pre-warm a web session and learn the Next.js buildId in the background."""
        try:
            self._fetch_next_data(f"{LEBONCOIN_HOST}/recherche?text=velo&sort=time&order=desc")
            logger.info("leboncoin: warm-up completed (buildId=%s)", self._next_build_id)
            return True
        except Exception as exc:
            logger.warning("leboncoin: warm-up failed: %s", exc)
            return False

    def metadata(self) -> dict[str, Any]:
        categories = []
        if lbc:
            for category in lbc.Category:
                key, path = self._category_info(category.value)
                categories.append(
                    {
                        "id": str(category.value),
                        "key": key or category.name.lower(),
                        "name": path[-1] if path else self._humanize_category_part(category.name),
                        "path": path,
                    }
                )
        return {
            "categories": categories,
            "category_aliases": CATEGORY_ALIASES,
            "sorts": sorted(SORT_PARAMS),
            "owner_types": ["private", "pro"],
            "location_formats": ["dept:75", "region:11", "paris", "ile_de_france", "d_75", "r_11", "48.8566,2.3522,10000"],
            "enriched_fields": [
                "condition",
                "brand",
                "old_price",
                "image_count",
                "shipping",
                "seller_rating",
                "options",
                "category_key",
                "category_path",
                "attributes_map when include_attributes=true",
            ],
        }

    def _single_flight(self, key: str, fn: Callable[[], T]) -> T:
        """Deduplicate concurrent identical upstream requests under `key`."""
        with self._lock:
            flight = self._inflight.get(key)
            if flight is None:
                flight = _InFlight()
                self._inflight[key] = flight
                leader = True
            else:
                leader = False
                self._traffic["deduped"] += 1
        if not leader:
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return flight.result
        try:
            result = fn()
            flight.result = result
            return result
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                self._inflight.pop(key, None)
            flight.event.set()

    def _build_search_payload(self, search_url: str, page_size: int, page_number: int) -> dict[str, Any]:
        if build_search_payload_with_url is None:
            raise LeboncoinError("lbc package is not available to build search payloads")
        parsed = urlparse(search_url)
        qparams = parse_qsl(parsed.query, keep_blank_values=True)
        # Work around lbc==1.1.3 bug: `shippable=1` without `locations=...` raises KeyError('location').
        shippable_flag = any(k == "shippable" and v == "1" for k, v in qparams)
        remaining = [(k, v) for k, v in qparams if k != "shippable"]
        if remaining:
            clean_url = urlunparse(parsed._replace(query=urlencode(remaining)))
            payload = build_search_payload_with_url(url=clean_url, limit=page_size, page=page_number)
        else:
            payload = {
                "filters": {},
                "limit": page_size,
                "limit_alu": 0,
                "offset": FRONTEND_PAGE_SIZE * (page_number - 1),
                "disable_total": False,
                "extend": True,
                "listing_source": "direct-search" if page_number == 1 else "pagination",
            }
        self._sanitize_payload(payload)
        if shippable_flag:
            payload.setdefault("filters", {}).setdefault("location", {})["shippable"] = True
        # Keep the web page semantics (a page is always FRONTEND_PAGE_SIZE ads wide) while
        # only downloading the ads we actually return: saves proxy bandwidth on small limits.
        payload["offset"] = FRONTEND_PAGE_SIZE * (page_number - 1)
        payload["limit_alu"] = 0  # drop sponsored "a la une" ads, they are never returned
        payload["disable_total"] = False
        payload.setdefault("filters", {}).setdefault("enums", {}).setdefault("ad_type", ["offer"])
        return payload

    def _fetch_search_json(self, search_url: str, page_number: int, page_size: int = FRONTEND_PAGE_SIZE) -> dict[str, Any]:
        page_size = max(1, min(int(page_size), FRONTEND_PAGE_SIZE))
        page_url = self._with_page(search_url, page_number)
        full_key = f"{page_url}|{FRONTEND_PAGE_SIZE}"
        cache_key = f"{page_url}|{page_size}"

        def check_cache() -> dict[str, Any] | None:
            cached = self._cached_json(full_key)
            if cached is not None:
                if page_size < FRONTEND_PAGE_SIZE and isinstance(cached.get("ads"), list):
                    return {**cached, "ads": cached["ads"][:page_size]}
                return cached
            if cache_key != full_key:
                return self._cached_json(cache_key)
            return None

        cached = check_cache()
        if cached is not None:
            return cached

        flight_key = full_key if self.web_fallback_active() else cache_key

        def load() -> dict[str, Any]:
            hit = check_cache()
            if hit is not None:
                return hit
            payload = self._build_search_payload(search_url, page_size, page_number)
            used_web = False

            def api_fetch(probe: bool) -> dict[str, Any]:
                if probe:
                    return self._request_json("POST", SEARCH_ENDPOINT, payload=payload, max_attempts=1)
                return self._request_json("POST", SEARCH_ENDPOINT, payload=payload)

            def web_fetch() -> dict[str, Any]:
                nonlocal used_web
                used_web = True
                return self._search_from_web(page_url)

            data = self._api_or_web(api_fetch, web_fetch)
            # Web pages always carry all 35 ads: cache the full page under full_key so any smaller/larger
            # limit on the same search page hits the cache without another 170-290 KB fetch.
            self._store_json(full_key if used_web else cache_key, data)
            self._remember_search_ads(data.get("ads") or [])
            return data

        data = self._single_flight(flight_key, load)
        if page_size < FRONTEND_PAGE_SIZE and isinstance(data.get("ads"), list) and len(data["ads"]) > page_size:
            return {**data, "ads": data["ads"][:page_size]}
        return data

    # ---- website fallback --------------------------------------------------------------------------------
    # 2026-12-03: DataDome started answering api.leboncoin.fr with a captcha to every mobile-app style call, from any
    # IP and any TLS fingerprint, while the website pages kept answering. The pages carry the same ad objects in
    # __NEXT_DATA__ (1.2 MB HTML -> ~170 KB gzipped via /_next/data/<buildId>/...json once the line's session is warm).

    def _api_or_web(self, api_call, web_call):
        now = time.monotonic()
        if now >= self._web_until:
            probe = self._web_strikes > 0
            try:
                result = api_call(probe)
                self._web_strikes = 0
                return result
            except LeboncoinError as exc:
                if "blocked" not in str(exc):
                    raise
                self._web_strikes += 1
                backoff = min(WEB_FALLBACK_SECONDS * (3 ** (self._web_strikes - 1)), WEB_FALLBACK_MAX_SECONDS)
                logger.warning("leboncoin: API blocked, reading the website pages for %d s", backoff)
        else:
            backoff = min(WEB_FALLBACK_SECONDS * (3 ** max(0, self._web_strikes - 1)), WEB_FALLBACK_MAX_SECONDS)
        data = web_call()
        self._web_until = max(self._web_until, time.monotonic() + backoff)
        return data

    def web_fallback_active(self) -> bool:
        return time.monotonic() < self._web_until

    @staticmethod
    def _next_data_url(url: str, build_id: str) -> str | None:
        parts = urlparse(url)
        path = parts.path.strip("/")
        if not path:
            return None
        base = f"{LEBONCOIN_HOST}/_next/data/{build_id}/{path}.json"
        return f"{base}?{parts.query}" if parts.query else base

    def _pick_web_proxy(self, attempt: int) -> str | None:
        """Prefer an already-warm, idle web line so /_next/data JSON is reused instead of warming all 50 lines."""
        if not self._pool:
            return None
        if not (self.settings.lbc_proxy_always or time.monotonic() < self._proxy_until):
            return None
        if attempt == 0 and self._next_build_id:
            ttl = max(0.0, float(self.settings.lbc_session_ttl))
            now = time.monotonic()
            with self._lock:
                warm_candidates = {
                    line
                    for line, entry in self._web_sessions.items()
                    if line is not None and entry[2] and not entry[3] and ttl > 0 and now - entry[1] < ttl
                }
            if warm_candidates:
                web_gap = min(max(0.0, float(self.settings.lbc_min_interval)), float(self.settings.lbc_proxy_line_gap))
                preferred = self._pool.acquire_preferred(warm_candidates, min_gap=web_gap)
                if preferred is not None:
                    return preferred
        return self._pick_proxy(attempt)

    def _resolve_proxy(self, proxy: str | None) -> str | None:
        """Resolve proxy hostname to a cached IPv4 address to avoid slow DNS lookups on the hot path."""
        if not proxy:
            return proxy
        ttl = max(0.0, float(self.settings.lbc_proxy_dns_ttl))
        if ttl <= 0:
            return proxy
        parsed = urlparse(proxy)
        hostname = parsed.hostname
        if not hostname:
            return proxy
        try:
            ipaddress.ip_address(hostname)
            return proxy
        except ValueError:
            pass

        now = time.monotonic()
        ip: str | None = None
        with self._lock:
            cached = self._dns_cache.get(hostname)
            if cached is not None and now - cached[0] < ttl:
                ip = cached[1]
        if ip is None:
            try:
                infos = socket.getaddrinfo(hostname, None, socket.AF_INET, socket.SOCK_STREAM)
                if not infos:
                    return proxy
                ip = str(infos[0][4][0])
                with self._lock:
                    self._dns_cache[hostname] = (time.monotonic(), ip)
            except OSError:
                return proxy

        netloc = parsed.netloc
        if "@" in netloc:
            userinfo, _ = netloc.rsplit("@", 1)
            prefix = f"{userinfo}@"
        else:
            prefix = ""
        port_str = f":{parsed.port}" if parsed.port is not None else ""
        return urlunparse(parsed._replace(netloc=f"{prefix}{ip}{port_str}"))

    def _acquire_web_session(self, proxy: str | None) -> tuple[Any, bool]:
        """Reuse a warm browser session per sticky line (keeps datadome cookie + TLS/H2 alive)."""
        ttl = max(0.0, float(self.settings.lbc_session_ttl))
        expired_ip = self._pool.session_expired(proxy)
        with self._lock:
            entry = self._web_sessions.get(proxy)
            if entry is not None and not expired_ip and ttl > 0 and time.monotonic() - entry[1] < ttl:
                entry[3] = True
                return entry[0], bool(entry[2])
        resolved = self._resolve_proxy(proxy)
        with self._lock:
            entry = self._web_sessions.get(proxy)
            if entry is not None and not expired_ip and ttl > 0 and time.monotonic() - entry[1] < ttl:
                entry[3] = True
                return entry[0], bool(entry[2])
            self._drop_web_session_locked(proxy)
            session = requests.Session(impersonate="chrome_android")
            if resolved:
                session.proxies = {"http": resolved, "https": resolved}
            self._web_sessions[proxy] = [session, time.monotonic(), False, True]
            return session, False

    def _mark_web_session_warm(self, proxy: str | None, session: Any) -> None:
        with self._lock:
            entry = self._web_sessions.get(proxy)
            if entry is not None and entry[0] is session:
                entry[2] = True

    def _release_web_session(self, proxy: str | None, session: Any) -> None:
        with self._lock:
            entry = self._web_sessions.get(proxy)
            if entry is not None and entry[0] is session:
                entry[3] = False

    def _drop_web_session_locked(self, proxy: Any = ...) -> None:
        targets = list(self._web_sessions) if proxy is ... else [proxy]
        for key in targets:
            entry = self._web_sessions.pop(key, None)
            if entry is not None:
                try:
                    entry[0].close()
                except Exception:
                    pass

    def _drop_web_session(self, proxy: Any = ...) -> None:
        with self._lock:
            self._drop_web_session_locked(proxy)

    def _fetch_next_data(self, url: str) -> dict[str, Any]:
        """Fetch pageProps from leboncoin.fr: uses /_next/data/<buildId>/...json on warm lines (~40% lighter
        and 4x faster), falling back automatically to HTML __NEXT_DATA__ on cold lines or after a deploy."""
        last_error = None
        for attempt in range(self.settings.lbc_max_retries + 3):
            proxy = self._pick_web_proxy(attempt)
            if proxy is None:
                self._throttle()
            session, is_warm = self._acquire_web_session(proxy)
            started = time.monotonic()
            try:
                build_id = self._next_build_id
                if is_warm and build_id:
                    nd_url = self._next_data_url(url, build_id)
                    if nd_url:
                        resp_json = session.get(
                            nd_url,
                            headers={
                                "Accept": "*/*",
                                "x-nextjs-data": "1",
                                "Accept-Language": "fr-FR,fr;q=0.9",
                                "Referer": f"{LEBONCOIN_HOST}/recherche",
                            },
                            timeout=(5, max(self.settings.lbc_timeout, 15)),
                            allow_redirects=False,
                        )
                        self._count_traffic(resp_json, nd_url, proxy, time.monotonic() - started, kind="web_json")
                        if resp_json.status_code == 200:
                            try:
                                payload = resp_json.json()
                            except Exception:
                                payload = None
                            pp = payload.get("pageProps") if isinstance(payload, dict) else None
                            if (
                                isinstance(pp, dict)
                                and not pp.get("__N_REDIRECT")
                                and not pp.get("__N_NOT_FOUND")
                                and ("searchData" in pp or "ad" in pp)
                            ):
                                self._pool.ok(proxy)
                                with self._lock:
                                    self._traffic["web_json"] += 1
                                return {"props": {"pageProps": pp}, "buildId": build_id}
                        elif resp_json.status_code == 404:
                            # Either a stale buildId after a Leboncoin deploy or a removed ad: verify via HTML below.
                            self._next_build_id = None
                        else:
                            last_error = f"HTTP {resp_json.status_code}" + (" captcha" if "captcha-delivery" in resp_json.text else "")
                            self._drop_web_session(proxy)
                            if proxy is not None:
                                self._rest_line(proxy, last_error)
                            logger.warning("leboncoin web json attempt %s failed via %s: %s", attempt + 1, "proxy" if proxy else "direct", last_error)
                            continue

                started = time.monotonic()
                response = session.get(url, headers={"Accept-Language": "fr-FR,fr;q=0.9"},
                                       timeout=(5, max(self.settings.lbc_timeout, 15)), allow_redirects=True)
                self._count_traffic(response, url, proxy, time.monotonic() - started, kind="web")
                if response.status_code in {404, 410}:
                    raise LeboncoinNotFound("Leboncoin resource not found")
                match = _NEXT_DATA_RE.search(response.text) if response.status_code == 200 else None
                if match:
                    parsed = json.loads(match.group(1))
                    if isinstance(parsed.get("buildId"), str) and parsed["buildId"]:
                        self._next_build_id = parsed["buildId"]
                    self._mark_web_session_warm(proxy, session)
                    self._pool.ok(proxy)
                    return parsed
                last_error = f"HTTP {response.status_code}" + (" captcha" if "captcha-delivery" in response.text else "")
                self._drop_web_session(proxy)
                if proxy is not None:
                    self._rest_line(proxy, last_error)
            except LeboncoinError:
                raise
            except Exception as exc:  # tarpitted exit, CONNECT refused, bad JSON...
                last_error = f"{type(exc).__name__}: {str(exc)[:80]}"
                log_traffic("leboncoin", "web", "error", 0, via=line_label(proxy), ms=(time.monotonic() - started) * 1000)
                self._drop_web_session(proxy)
                if proxy is not None:
                    self._rest_line(proxy, type(exc).__name__)
            finally:
                self._release_web_session(proxy, session)
            logger.warning("leboncoin web page attempt %s failed via %s: %s", attempt + 1, "proxy" if proxy else "direct", last_error)
        raise LeboncoinError(f"Leboncoin web page failed after retries: {last_error}")

    def _hedged_fetch_next_data(self, url: str) -> dict[str, Any]:
        """Race a slow web exit against a second proxy line after `lbc_hedge_after` seconds."""
        hedge_after = max(0.0, float(self.settings.lbc_hedge_after))
        proxy_active = (
            len(self._pool) >= 2
            and (self.settings.lbc_proxy_always or time.monotonic() < self._proxy_until)
        )
        if hedge_after <= 0 or not proxy_active:
            return self._fetch_next_data(url)

        def run_in_daemon() -> Future[dict[str, Any]]:
            fut: Future[dict[str, Any]] = Future()

            def worker() -> None:
                try:
                    fut.set_result(self._fetch_next_data(url))
                except BaseException as exc:
                    fut.set_exception(exc)

            threading.Thread(target=worker, name="lbc-hedge", daemon=True).start()
            return fut

        first = run_in_daemon()
        done, _ = futures_wait([first], timeout=hedge_after)
        if first in done:
            return first.result()

        with self._lock:
            self._traffic["hedged"] += 1
        logger.debug("leboncoin: hedging slow web request after %.2fs for %s", hedge_after, url)
        second = run_in_daemon()

        done, pending = futures_wait([first, second], return_when=FIRST_COMPLETED)
        first_err: BaseException | None = None
        for fut in done:
            try:
                return fut.result()
            except LeboncoinNotFound:
                raise
            except BaseException as exc:
                first_err = exc

        for fut in pending:
            try:
                return fut.result()
            except BaseException as exc:
                first_err = exc
        assert first_err is not None
        raise first_err

    def _search_from_web(self, page_url: str) -> dict[str, Any]:
        data = self._hedged_fetch_next_data(page_url)
        found = ((data.get("props") or {}).get("pageProps") or {}).get("searchData")
        if not isinstance(found, dict) or not isinstance(found.get("ads"), list):
            raise LeboncoinError("Leboncoin web page carries no search data")
        out = {k: found.get(k) for k in ("total", "total_all", "total_pro", "total_private", "total_shippable", "max_pages", "pivot")}
        out["ads"] = list(found["ads"])
        return out

    def _ad_from_web(self, ad_id: str) -> dict[str, Any]:
        data = self._hedged_fetch_next_data(f"{LEBONCOIN_HOST}/ad/collection/{ad_id}")
        ad = ((data.get("props") or {}).get("pageProps") or {}).get("ad")
        if not isinstance(ad, dict) or not ad:
            raise LeboncoinNotFound("Leboncoin resource not found")
        return ad

    @staticmethod
    def _sanitize_payload(payload: dict[str, Any]) -> None:
        """Work around two bugs in lbc.utils.build_search_payload_with_url.

        It never percent-decodes query values (so `text=nike+tn` is searched literally), and
        its `page` guard tests the value instead of the key, turning `&page=2` into a bogus
        `filters.enums.page` that makes the API return zero ads.
        """
        filters = payload.get("filters")
        if not isinstance(filters, dict):
            return
        enums = filters.get("enums")
        if isinstance(enums, dict):
            enums.pop("page", None)
            for key, values in list(enums.items()):
                if isinstance(values, list):
                    enums[key] = [unquote_plus(str(value)) for value in values]
            if not enums:
                filters.pop("enums", None)
        keywords = filters.get("keywords")
        if isinstance(keywords, dict) and isinstance(keywords.get("text"), str):
            keywords["text"] = unquote_plus(keywords["text"])

    def _remember_search_ads(self, ads: list[Any]) -> None:
        """Keep ad objects returned by search (complete except `body`) to answer `include_body=false` /ad lookups."""
        max_entries = max(0, int(self.settings.lbc_ad_cache_max_entries))
        if self.settings.lbc_ad_cache_ttl <= 0 or max_entries <= 0:
            return
        now = time.monotonic()
        with self._lock:
            for ad in ads:
                if not isinstance(ad, dict) or ad.get("list_id") is None:
                    continue
                ad_id = str(ad["list_id"])
                if len(self._search_ad_summaries) >= max_entries and ad_id not in self._search_ad_summaries:
                    oldest = min(self._search_ad_summaries, key=lambda k: self._search_ad_summaries[k][0])
                    self._search_ad_summaries.pop(oldest, None)
                self._search_ad_summaries[ad_id] = (now, ad)

    def _fetch_ad_json(self, ad_id: str, *, include_body: bool = True) -> dict[str, Any]:
        if ad_id in self._gone:
            raise LeboncoinNotFound("Leboncoin resource not found")
        cache_key = f"ad:{ad_id}"
        cached = self._cached_json(cache_key, ttl=self.settings.lbc_ad_cache_ttl)
        if cached is not None:
            return cached
        if not include_body and self.settings.lbc_ad_cache_ttl > 0:
            with self._lock:
                summary = self._search_ad_summaries.get(ad_id)
                if summary is not None and time.monotonic() - summary[0] <= self.settings.lbc_ad_cache_ttl:
                    self._traffic["cache_hits"] += 1
                    log_traffic("leboncoin", "ad", "cache", 0)
                    return summary[1]

        def load() -> dict[str, Any]:
            if ad_id in self._gone:
                raise LeboncoinNotFound("Leboncoin resource not found")
            hit = self._cached_json(cache_key, ttl=self.settings.lbc_ad_cache_ttl)
            if hit is not None:
                return hit

            def api_fetch(probe: bool) -> dict[str, Any]:
                url = AD_ENDPOINT.format(ad_id=ad_id)
                if probe:
                    return self._request_json("GET", url, needs_cookie=True, max_attempts=1)
                return self._request_json("GET", url, needs_cookie=True)

            try:
                data = self._api_or_web(api_fetch, lambda: self._ad_from_web(ad_id))
            except LeboncoinNotFound:
                with self._lock:
                    self._gone[ad_id] = time.time()
                    if len(self._gone) > 20000:
                        self._gone.pop(next(iter(self._gone)))
                raise
            self._store_json(cache_key, data)
            return data

        return self._single_flight(cache_key, load)

    def _cache_for_key(self, key: str) -> tuple[dict[str, tuple[float, dict[str, Any]]], int]:
        if key.startswith("ad:"):
            return self._ad_cache, max(0, int(self.settings.lbc_ad_cache_max_entries))
        return self._next_data_cache, max(0, int(self.settings.lbc_cache_max_entries))

    def _cached_json(self, key: str, ttl: float | None = None) -> dict[str, Any] | None:
        ttl = max(0.0, float(self.settings.lbc_cache_ttl if ttl is None else ttl))
        if ttl <= 0:
            return None
        cache, _ = self._cache_for_key(key)
        now = time.monotonic()
        with self._lock:
            cached = cache.get(key)
            if not cached:
                return None
            cached_at, data = cached
            if now - cached_at > ttl:
                cache.pop(key, None)
                return None
            self._traffic["cache_hits"] += 1
        log_traffic("leboncoin", "ad" if key.startswith("ad:") else "search", "cache", 0)
        return data

    def _store_json(self, key: str, data: dict[str, Any]) -> None:
        cache, max_entries = self._cache_for_key(key)
        ttl = self.settings.lbc_ad_cache_ttl if key.startswith("ad:") else self.settings.lbc_cache_ttl
        if ttl <= 0 or max_entries <= 0:
            return
        with self._lock:
            if len(cache) >= max_entries and key not in cache:
                oldest_key = min(cache, key=lambda k: cache[k][0])
                cache.pop(oldest_key, None)
            cache[key] = (time.monotonic(), data)

    def _new_session(self, proxy: str | None) -> Any:
        impersonate = random.choice(self.settings.impersonates())
        session = requests.Session(impersonate=impersonate)
        session.headers.update(self._headers(impersonate))
        resolved = self._resolve_proxy(proxy)
        if resolved:
            session.proxies = {"http": resolved, "https": resolved}
        return session

    def _acquire_session(self, proxy: str | None) -> Any:
        """Reuse the line's warm session (cookies, connection) instead of re-handshaking every call."""
        ttl = max(0.0, float(self.settings.lbc_session_ttl))
        expired_ip = self._pool.session_expired(proxy)
        with self._lock:
            entry = self._sessions.get(proxy)
            if entry is not None and not expired_ip and ttl > 0 and time.monotonic() - entry[1] < ttl:
                return entry[0]
        session = self._new_session(proxy)
        with self._lock:
            entry = self._sessions.get(proxy)
            if entry is not None and not expired_ip and ttl > 0 and time.monotonic() - entry[1] < ttl:
                try:
                    session.close()
                except Exception:
                    pass
                return entry[0]
            self._drop_session_locked(proxy)
            self._sessions[proxy] = (session, time.monotonic())
            return session

    def _drop_session_locked(self, proxy: Any = ...) -> None:
        targets = list(self._sessions) if proxy is ... else [proxy]
        for key in targets:
            entry = self._sessions.pop(key, None)
            self._datadome_saved.pop(key, None)
            if entry is not None:
                try:
                    entry[0].close()
                except Exception:
                    pass

    def _drop_session(self, proxy: Any = ...) -> None:
        """Drop one line's session, or every session when called without argument."""
        with self._lock:
            self._drop_session_locked(proxy)

    def close(self) -> None:
        """Release the warm sessions and caches on shutdown."""
        with self._lock:
            self._drop_session_locked()
            self._drop_web_session_locked()
            self._next_data_cache.clear()
            self._ad_cache.clear()
            self._search_ad_summaries.clear()
            self._dns_cache.clear()

    def cache_stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "search": len(self._next_data_cache),
                "ad": len(self._ad_cache),
                "search_summaries": len(self._search_ad_summaries),
                "web_sessions": len(self._web_sessions),
                "dns_entries": len(self._dns_cache),
                "has_build_id": bool(self._next_build_id),
            }

    def _strip_datadome(self, session: Any, line: str | None = None) -> None:
        """Remove the DataDome cookie before a search, but keep it aside (per line) for the ad endpoint."""
        for cookie in list(session.cookies.jar):
            if cookie.name == "datadome":
                self._datadome_saved[line] = (cookie.value, cookie.domain, cookie.path)
                session.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)

    def _prime_session(self, session: Any, line: str | None = None) -> None:
        """Mint a DataDome cookie with the cheapest request that produces one.

        The homepage works but weighs ~400KB; a 1-result search POST is ~8KB and mints the
        same cookie, so we use that instead.
        """
        if session.cookies.get("datadome"):
            return
        saved = self._datadome_saved.get(line)
        if saved is not None:
            # Reuse the cookie minted by an earlier search on this line: no extra priming request.
            value, domain, path = saved
            session.cookies.set("datadome", value, domain=domain, path=path)
            return
        started = time.monotonic()
        response = session.post(
            SEARCH_ENDPOINT,
            json={
                "filters": {},
                "limit": 1,
                "limit_alu": 0,
                "offset": 0,
                "disable_total": True,
                "extend": False,
                "listing_source": "direct-search",
            },
            timeout=self.settings.lbc_timeout,
        )
        self._count_traffic(response, SEARCH_ENDPOINT, line, time.monotonic() - started, kind="prime")

    def _request_json(
        self,
        method: str,
        url: str,
        payload: dict[str, Any] | None = None,
        needs_cookie: bool = False,
        max_attempts: int | None = None,
    ) -> dict[str, Any]:
        last_error = None
        saw_blocked = False
        total_attempts = max(1, max_attempts) if max_attempts is not None else self.settings.lbc_max_retries + 1
        for attempt in range(total_attempts):
            started_at = time.monotonic()
            proxy = self._pick_proxy(attempt)
            if proxy is None:
                # Direct mode only: with the proxy pool each IP is paced by the pool, and a global
                # spacing would serialize the agents' parallel calls for nothing.
                self._throttle()
            session = self._acquire_session(proxy)
            try:
                if needs_cookie:
                    self._prime_session(session, proxy)
                else:
                    # The search endpoint 403s any session that carries a DataDome cookie, and every
                    # response (even a 200) sets one: reusing the session as-is makes every search
                    # after the first fail. Only the ad endpoint needs the cookie.
                    self._strip_datadome(session, proxy)
                started = time.monotonic()
                response = session.request(method, url, json=payload, timeout=self.settings.lbc_timeout)
                elapsed = time.monotonic() - started
                self._count_traffic(response, url, proxy, elapsed)
                if elapsed > self.settings.lbc_slow_session_seconds:
                    # The session is pinned to one residential exit IP for its whole life, so a
                    # slow answer means every later call would be slow too. Retire it and let the
                    # next request draw a new IP; the current response is still usable.
                    self._drop_session(proxy)
                if response.status_code == 403:
                    # A burnt residential exit IP, not a rate limit: the next connection gets a
                    # different one, so reconnect immediately instead of backing off.
                    saw_blocked = True
                    last_error = "blocked: HTTP 403"
                    self._drop_session(proxy)
                    if needs_cookie:
                        self._datadome_saved.pop(proxy, None)  # the ad endpoint rejected this cookie
                    if proxy is None:
                        self._enter_proxy_mode()
                    else:
                        self._rest_line(proxy, "HTTP 403")
                elif response.status_code == 429:
                    last_error = "rate limited: HTTP 429"
                    self._drop_session(proxy)
                    if proxy is not None:
                        self._rest_line(proxy, "HTTP 429")
                    time.sleep(min(2**attempt, 8))
                elif response.status_code in {404, 410}:
                    raise LeboncoinNotFound("Leboncoin resource not found")
                elif response.status_code >= 400:
                    last_error = f"HTTP {response.status_code}"
                    time.sleep(min(2**attempt, 8))
                else:
                    self._pool.ok(proxy)
                    try:
                        return response.json()
                    except Exception as exc:
                        last_error = f"invalid JSON response: {exc}"
                        time.sleep(min(2**attempt, 8))
            except LeboncoinError:
                raise
            except Exception as exc:
                # Usually a tarpitted exit IP timing out; a fresh connection re-rolls it.
                last_error = f"{type(exc).__name__}: {exc}"
                self._drop_session(proxy)
                log_traffic("leboncoin", self._traffic_kind(url), "error", 0, via=line_label(proxy),
                            ms=(time.monotonic() - started_at) * 1000)
                if proxy is not None:
                    # The gateway could not open this sticky session (CONNECT 503, abrupt close, timeout):
                    # rest the line so the retry, and the next calls, take a healthy IP.
                    self._rest_line(proxy, type(exc).__name__)
            logger.warning(
                "leboncoin attempt %s/%s failed via %s: %s",
                attempt + 1,
                total_attempts,
                "proxy" if proxy else "direct",
                last_error,
            )
        if saw_blocked and (not last_error or "blocked" not in last_error):
            last_error = f"blocked: HTTP 403 (last attempt: {last_error})"
        raise LeboncoinError(f"Leboncoin request failed after retries: {last_error}")

    def _throttle(self) -> None:
        """Space out upstream calls without blocking cache readers.

        The sleep is held under the dedicated throttle lock so concurrent callers
        still queue (that is the point of the pacing), while `_lock` stays free for
        cache and session bookkeeping.
        """
        with self._throttle_lock:
            elapsed = time.monotonic() - self._last_request
            wait_for = self.settings.lbc_min_interval - elapsed
            if wait_for > 0:
                time.sleep(wait_for)
            self._last_request = time.monotonic()

    def _enter_proxy_mode(self) -> None:
        """After a direct 403, route through the proxy pool for the cooldown window."""
        if not self.settings.proxy_urls():
            return
        cooldown = max(0.0, float(self.settings.lbc_proxy_cooldown))
        with self._lock:
            already = self._proxy_until > time.monotonic()
            self._proxy_until = time.monotonic() + cooldown
        if not already:
            logger.warning("leboncoin: 403 on direct IP, switching to proxy for %.0f s", cooldown)

    @staticmethod
    def _traffic_kind(url: str) -> str:
        if "/finder/search" in url:
            return "search"
        if "/classified/" in url:
            return "ad"
        return "other"

    def _count_traffic(self, response: Any, url: str, proxy: str | None = None, elapsed: float | None = None,
                       kind: str | None = None) -> None:
        size = int(getattr(response, "download_size", 0) or 0)
        log_traffic("leboncoin", kind or self._traffic_kind(url), response.status_code, size,
                    enc=response.headers.get("content-encoding"), via=line_label(proxy),
                    ms=None if elapsed is None else elapsed * 1000)
        with self._lock:
            self._traffic["requests"] += 1
            self._traffic["wire_bytes"] += size
            if response.status_code == 200 and size > 4000 and not response.headers.get("content-encoding"):
                self._traffic["uncompressed"] += 1
                logger.warning("leboncoin: uncompressed response for %s (%d bytes)", url, size)

    def traffic(self) -> dict[str, int]:
        with self._lock:
            return dict(self._traffic)

    def _rest_line(self, proxy: str, reason: str) -> None:
        """A 403/429 rests this proxy line; its session is dropped, the next attempt takes another IP."""
        self._pool.rest(proxy)
        with self._lock:
            self._traffic["line_switches"] += 1
        logger.warning("leboncoin: %s on %s, line rested (%d/%d resting, %d saturated)", reason, line_label(proxy),
                       self._pool.stats()["resting"], len(self._pool), self._pool.saturated)

    def _pick_proxy(self, attempt: int) -> str | None:
        """The proxy line idle the longest, waiting first if every IP was used too recently."""
        if not self._pool:
            return None
        if not (self.settings.lbc_proxy_always or time.monotonic() < self._proxy_until):
            return None
        line, wait = self._pool.acquire()
        if wait > 0:
            time.sleep(wait)
        return line

    def pool_stats(self) -> dict[str, int]:
        return self._pool.stats()

    @staticmethod
    def _headers(impersonate: str = "safari_ios") -> dict[str, str]:
        return {
            "User-Agent": LeboncoinClient._mobile_user_agent(impersonate),
            "Accept": "application/json",
            "Accept-Language": "fr-FR,fr;q=0.9,en-US;q=0.8,en;q=0.7",
            "Content-Type": "application/json",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-site",
        }

    @staticmethod
    def _mobile_user_agent(impersonate: str = "safari_ios") -> str:
        # Keep the announced OS consistent with the TLS fingerprint we impersonate.
        if "ios" in impersonate or impersonate.startswith("safari"):
            os_version = random.choice(["18.4", "18.5", "18.6", "26.0", "26.1"])
            return f"LBC;iOS;{os_version};iPhone;phone;{uuid.uuid4()};wifi;101.44.0"
        os_version = random.choice(["12", "13", "14", "15"])
        model = random.choice(["Pixel 7", "Pixel 8", "SM-S918B", "SM-A546B"])
        return f"LBC;Android;{os_version};{model};phone;{uuid.uuid4().hex[:16]};wifi;100.85.2"

    def _build_search_url(
        self,
        *,
        text: str | None,
        category: str | None,
        location: str | None,
        lat: float | None,
        lng: float | None,
        radius: int | None,
        price_min: float | None,
        price_max: float | None,
        sort: str,
        page: int,
        url: str | None,
        owner_type: str | None = None,
        shippable: bool | None = None,
        urgent: bool | None = None,
    ) -> str:
        if url:
            parsed_url = urlparse(url if url.startswith("http") else f"{LEBONCOIN_HOST}{url}")
            host_ok = parsed_url.netloc.lower().removeprefix("www.") == "leboncoin.fr"
            if not host_ok or not parsed_url.path.rstrip("/").startswith("/recherche"):
                raise LeboncoinInvalid(
                    "URL non prise en charge : utiliser une adresse de recherche Leboncoin "
                    "(https://www.leboncoin.fr/recherche?text=...&category=...&price=10-60), "
                    "ou les paramètres text, category, location, price_min, price_max.")
            return self._with_page(url, page)

        params: dict[str, str] = {}
        if text:
            params["text"] = text
        category_id = self._category_id(category)
        if category_id:
            params["category"] = category_id
        location_value = self._location_value(location=location, lat=lat, lng=lng, radius=radius)
        if location_value:
            params["locations"] = location_value
        price_value = self._range_value(price_min, price_max)
        if price_value:
            params["price"] = price_value
        if owner_type is not None:
            clean_owner = owner_type.strip().lower()
            if clean_owner not in {"private", "pro"}:
                raise LeboncoinInvalid(f"Invalid owner_type: {owner_type} (expected 'private' or 'pro')")
            params["owner_type"] = clean_owner
        if shippable:
            params["shippable"] = "1"
        if urgent:
            params["urgent"] = "1"
        params.update(SORT_PARAMS.get(self._key(sort), SORT_PARAMS["newest"]))
        if page > 1:
            params["page"] = str(page)
        return f"{LEBONCOIN_HOST}/recherche?{urlencode(params)}"

    @staticmethod
    def _with_page(url: str, page: int) -> str:
        parsed = urlparse(url if url.startswith("http") else f"{LEBONCOIN_HOST}{url}")
        params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        if page > 1:
            params["page"] = str(page)
        else:
            params.pop("page", None)
        return urlunparse(parsed._replace(query=urlencode(params)))

    def _category_id(self, category: str | None) -> str | None:
        if not category:
            return None
        clean = str(category).strip()
        if clean.isdigit():
            return clean
        key = self._key(clean)
        if key in CATEGORY_ALIASES:
            return CATEGORY_ALIASES[key]
        if lbc:
            for item in lbc.Category:
                if self._key(item.name) == key:
                    return item.value
        raise LeboncoinInvalid(f"Unknown category: {category}")

    def _location_value(self, **kwargs: Any) -> str | None:
        try:
            return self._parse_location(**kwargs)
        except (TypeError, ValueError):
            raise LeboncoinInvalid(f"Invalid location: {kwargs.get('location')}") from None

    def _parse_location(
        self,
        *,
        location: str | None,
        lat: float | None,
        lng: float | None,
        radius: int | None,
    ) -> str | None:
        if lat is not None and lng is not None:
            safe_radius = int(radius or 10000)
            return f"p_api__{lat}_{lng}_{safe_radius}_{safe_radius}"
        if not location:
            return None

        clean = location.strip()
        lowered = clean.lower()
        if "__" in clean or lowered.startswith(("d_", "r_", "p_")):
            return clean
        if "," in clean:
            parts = [part.strip() for part in clean.split(",")]
            if len(parts) >= 2:
                safe_radius = int(float(parts[2])) if len(parts) >= 3 and parts[2] else 10000
                return f"p_api__{float(parts[0])}_{float(parts[1])}_{safe_radius}_{safe_radius}"
        for prefix in ["dept:", "department:", "departement:", "département:"]:
            if lowered.startswith(prefix):
                return f"d_{int(clean.split(':', 1)[1])}"
        if lowered.startswith("region:") or lowered.startswith("région:"):
            return f"r_{int(clean.split(':', 1)[1])}"
        if clean.isdigit():
            return f"d_{int(clean)}"

        key = self._key(clean)
        if lbc:
            for department in lbc.Department:
                if self._key(department.name) == key:
                    return f"d_{department.value[2]}"
            for region in lbc.Region:
                if self._key(region.name) == key:
                    return f"r_{region.value[0]}"
        raise LeboncoinInvalid(f"Unknown location: {location}")

    @staticmethod
    def _range_value(minimum: float | None, maximum: float | None) -> str | None:
        if minimum is None and maximum is None:
            return None
        left_value = 0 if minimum is None and maximum is not None else minimum
        left = "" if left_value is None else str(int(left_value) if float(left_value).is_integer() else left_value)
        right = "" if maximum is None else str(int(maximum) if float(maximum).is_integer() else maximum)
        return f"{left}-{right}"

    def _normalize_ad(
        self,
        ad: dict[str, Any],
        *,
        include_image: bool,
        include_images: bool,
        include_body: bool,
        include_owner: bool,
        include_attributes: bool,
        include_coordinates: bool,
        include_raw: bool,
    ) -> SearchResult:
        ad_id = ad.get("list_id")
        url = self._absolute_url(ad.get("url"))
        images = self._images(ad)
        attributes = ad.get("attributes")
        attribute_lookup = self._attribute_lookup(attributes)
        category_key, category_path = self._category_info(ad.get("category_id"))
        final_price, final_price_note = self._final_price_info(ad, self._attribute_values(attribute_lookup, "shipping_type"))
        return SearchResult(
            id=ad_id,
            title=ad.get("subject"),
            body=ad.get("body") if include_body else None,
            brand=self._brand(ad.get("brand"), attribute_lookup),
            category_id=str(ad.get("category_id")) if ad.get("category_id") is not None else None,
            category_name=ad.get("category_name"),
            category_key=category_key,
            category_path=category_path,
            ad_type=ad.get("ad_type"),
            status=ad.get("status"),
            condition=self._attribute_value(attribute_lookup, "condition"),
            price=self._price(ad),
            old_price=self._float_value(self._attribute_value(attribute_lookup, "old_price")),
            currency="EUR",
            buyer_fee=self._cents_to_euros((ad.get("buyer_fee") or {}).get("amount")) if isinstance(ad.get("buyer_fee"), dict) else None,
            final_price=final_price,
            final_price_note=final_price_note,
            url=url,
            image=images[0] if include_image and images else None,
            image_count=self._image_count(ad, images),
            # `or None` so an ad without photos omits the key instead of shipping
            # `"images": []` to the model for no information.
            images=(images or None) if include_images else None,
            first_publication_date=ad.get("first_publication_date"),
            index_date=ad.get("index_date"),
            location=self._compact_location(ad.get("location"), include_coordinates=include_coordinates),
            owner=self._compact_owner(ad.get("owner")) if include_owner else None,
            seller_rating=self._seller_rating(attribute_lookup),
            shipping=self._shipping(attribute_lookup, ad.get("shipping_fees")),
            options=self._compact_options(ad.get("options"), ad.get("is_boosted")),
            attributes=self._compact_attributes(attributes) if include_attributes else None,
            attributes_map=self._attributes_map(attributes) if include_attributes else None,
            raw=ad if include_raw else None,
        )

    @staticmethod
    def _price(ad: dict[str, Any]) -> float | None:
        cents = ad.get("price_cents")
        if isinstance(cents, (int, float)):
            return float(cents) / 100
        price = ad.get("price")
        if isinstance(price, list) and price:
            price = price[0]
        try:
            return float(price) if price is not None else None
        except (TypeError, ValueError):
            return None

    def _brand(self, value: Any, attributes: dict[str, dict[str, Any]]) -> str | None:
        for key, attribute in attributes.items():
            if key == "brand" or key.endswith("_brand"):
                brand = self._clean_text(attribute.get("value_label") or attribute.get("value"))
                if brand:
                    return brand
        if not isinstance(value, str):
            return None
        clean = value.strip()
        if not clean or clean.lower() == "leboncoin":
            return None
        return clean

    @staticmethod
    def _images(ad: dict[str, Any]) -> list[str]:
        raw = ad.get("images") or {}
        if not isinstance(raw, dict):
            return []
        for key in ["urls_large", "urls", "thumb_url"]:
            value = raw.get(key)
            if isinstance(value, list):
                return [url for url in value if isinstance(url, str)]
            if isinstance(value, str):
                return [value]
        return []

    @staticmethod
    def _image_count(ad: dict[str, Any], images: list[str]) -> int | None:
        raw = ad.get("images") or {}
        if isinstance(raw, dict) and isinstance(raw.get("nb_images"), int):
            return raw["nb_images"]
        return len(images) or None

    @staticmethod
    def _compact_location(location: Any, *, include_coordinates: bool) -> dict[str, Any] | None:
        if not isinstance(location, dict):
            return None
        keys = ["region_name", "department_name", "city_label", "city", "zipcode"]
        if include_coordinates:
            keys += ["lat", "lng"]
        return {key: location.get(key) for key in keys if location.get(key) is not None}

    @staticmethod
    def _compact_owner(owner: Any) -> dict[str, Any] | None:
        if not isinstance(owner, dict):
            return None
        keys = ["user_id", "name", "type", "profile_id", "store_id", "siren"]
        return {key: owner.get(key) for key in keys if owner.get(key) is not None}

    def _seller_rating(self, attributes: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
        score = self._float_value(self._attribute_value(attributes, "rating_score"))
        count = self._int_value(self._attribute_value(attributes, "rating_count"))
        if score is None and count is None:
            return None
        return {key: value for key, value in {"score": score, "count": count}.items() if value is not None}

    @staticmethod
    def _cents_to_euros(value: Any) -> float | None:
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return round(value / 100, 2)

    def _shipping_fees(self, fees: Any) -> list[dict[str, Any]]:
        """Per-carrier delivery price (EUR) as exposed by the search endpoint (`shipping_fees`, in cents)."""
        result = []
        if isinstance(fees, list):
            for fee in fees:
                if not isinstance(fee, dict):
                    continue
                price = self._cents_to_euros(fee.get("price"))
                if price is not None and fee.get("shipping_type"):
                    result.append({"method": fee["shipping_type"], "price": price})
        return result

    def _final_price_info(self, ad: dict[str, Any], methods: list[str] | None = None) -> tuple[float | None, str | None]:
        """Final price to show: price + buyer fee + cheapest delivery, or the bare price for in-person only."""
        price = self._price(ad)
        if price is None:
            return None, None
        fees = self._shipping_fees(ad.get("shipping_fees"))
        if fees:
            buyer_fee = 0.0
            if isinstance(ad.get("buyer_fee"), dict):
                buyer_fee = self._cents_to_euros(ad["buyer_fee"].get("amount")) or 0.0
            cheapest = min(fees, key=lambda fee: fee["price"])
            total = round(price + buyer_fee + cheapest["price"], 2)
            return total, f"Prix + frais de service + livraison {cheapest['method']} (la moins chère) ; hors main propre."
        if methods and set(methods) <= {"face_to_face"}:
            return price, "Remise en main propre uniquement : pas de livraison ni de frais de service."
        return None, None

    def _shipping(self, attributes: dict[str, dict[str, Any]], fees: Any = None) -> dict[str, Any] | None:
        data = {
            "fees": self._shipping_fees(fees),
            "shippable": self._bool_value(self._attribute_value(attributes, "shippable")),
            "methods": self._attribute_values(attributes, "shipping_type"),
            "parcel_size": self._attribute_value(attributes, "estimated_parcel_size"),
            "parcel_weight_g": self._int_value(self._attribute_value(attributes, "estimated_parcel_weight")),
            "bundleable": self._bool_value(self._attribute_value(attributes, "is_bundleable")),
            "purchase_available": self._bool_value(self._attribute_value(attributes, "purchase_cta_visible")),
            "negotiation_available": self._bool_value(self._attribute_value(attributes, "negotiation_cta_visible")),
        }
        compact = {key: value for key, value in data.items() if value not in (None, [], {})}
        return compact or None

    @staticmethod
    def _compact_options(options: Any, is_boosted: Any) -> dict[str, Any] | None:
        compact: dict[str, Any] = {}
        if isinstance(options, dict):
            for key in ["booster", "urgent", "gallery", "photosup", "sub_toplist", "highlight", "display_as_alu"]:
                value = options.get(key)
                if value is not None:
                    compact[key] = value
        if is_boosted is not None:
            compact["is_boosted"] = is_boosted
        return compact or None

    @staticmethod
    def _compact_attributes(attributes: Any) -> list[dict[str, Any]] | None:
        if not isinstance(attributes, list):
            return None
        compact = []
        for attribute in attributes:
            if not isinstance(attribute, dict):
                continue
            compact.append(
                {
                    key: value
                    for key, value in {
                        "key": attribute.get("key"),
                        "label": attribute.get("key_label"),
                        "value": attribute.get("value_label") or attribute.get("value"),
                        "values": attribute.get("values_label") or attribute.get("values"),
                    }.items()
                    if value is not None
                }
            )
        return compact or None

    @staticmethod
    def _attribute_lookup(attributes: Any) -> dict[str, dict[str, Any]]:
        if not isinstance(attributes, list):
            return {}
        lookup: dict[str, dict[str, Any]] = {}
        for attribute in attributes:
            if isinstance(attribute, dict) and isinstance(attribute.get("key"), str):
                lookup[attribute["key"]] = attribute
        return lookup

    @staticmethod
    def _attributes_map(attributes: Any) -> dict[str, Any] | None:
        compact = LeboncoinClient._compact_attributes(attributes)
        if not compact:
            return None
        mapped = {}
        for attribute in compact:
            key = attribute.get("key")
            if not key:
                continue
            mapped[key] = {name: value for name, value in attribute.items() if name != "key"}
        return mapped or None

    @staticmethod
    def _attribute_value(attributes: dict[str, dict[str, Any]], key: str) -> str | None:
        attribute = attributes.get(key)
        if not attribute:
            return None
        value = attribute.get("value_label") or attribute.get("value")
        return LeboncoinClient._clean_text(value)

    @staticmethod
    def _attribute_values(attributes: dict[str, dict[str, Any]], key: str) -> list[str] | None:
        attribute = attributes.get(key)
        if not attribute:
            return None
        values = attribute.get("values_label") or attribute.get("values")
        if isinstance(values, list):
            clean_values = [LeboncoinClient._clean_text(value) for value in values]
            return [value for value in clean_values if value]
        clean = LeboncoinClient._clean_text(values)
        return [clean] if clean else None

    @staticmethod
    def _clean_text(value: Any) -> str | None:
        if value is None:
            return None
        clean = str(value).strip()
        return clean or None

    @staticmethod
    def _float_value(value: Any) -> float | None:
        try:
            return float(value) if value is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _int_value(value: Any) -> int | None:
        try:
            return int(float(value)) if value is not None else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _bool_value(value: Any) -> bool | None:
        if isinstance(value, bool):
            return value
        if value is None:
            return None
        clean = str(value).strip().lower()
        if clean in {"true", "1", "yes", "oui"}:
            return True
        if clean in {"false", "0", "no", "non"}:
            return False
        return None

    def _category_info(self, category_id: Any) -> tuple[str | None, list[str] | None]:
        if category_id is None or not lbc:
            return None, None
        category_value = str(category_id)
        for category in lbc.Category:
            if str(category.value) == category_value:
                key = category.name.lower()
                parent_names = [
                    item.name
                    for item in lbc.Category
                    if item.name != category.name and category.name.startswith(f"{item.name}_")
                ]
                if parent_names:
                    parent = max(parent_names, key=len)
                    child = category.name.removeprefix(f"{parent}_")
                    return key, [self._humanize_category_part(parent), self._humanize_category_part(child)]
                return key, [self._humanize_category_part(category.name)]
        return None, None

    @staticmethod
    def _humanize_category_part(value: str) -> str:
        return value.replace("DEMPLOI", "D'EMPLOI").replace("_", " ").title()

    @staticmethod
    def _absolute_url(url: Any) -> str | None:
        if not isinstance(url, str) or not url:
            return None
        if url.startswith("http"):
            return url
        if url.startswith("/"):
            return f"{LEBONCOIN_HOST}{url}"
        return f"{LEBONCOIN_HOST}/{url}"

    @staticmethod
    def _key(value: str) -> str:
        normalized = unicodedata.normalize("NFKD", value)
        ascii_value = "".join(char for char in normalized if not unicodedata.combining(char))
        return re.sub(r"[^a-z0-9]+", "_", ascii_value.lower()).strip("_")
