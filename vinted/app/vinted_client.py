import asyncio
import html as html_lib
import json
import math
import re
import socket
import ssl
import statistics
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import logging
from selectolax.lexbor import LexborHTMLParser

from app.catalog import euro_amount, parse_catalog
from app.config import Settings
from app.proxy_pool import ProxyPool, line_label
from app.traffic_log import log_traffic
from app.models import DomainPriceStats, PriceStats, SearchResult
from app.reference import ancestry, fold, parse_brands, parse_catalogs, size_group, size_options

logger = logging.getLogger(__name__)


DOMAIN_HOSTS = {
    "fr": "www.vinted.fr",
    "de": "www.vinted.de",
    "it": "www.vinted.it",
    "es": "www.vinted.es",
}

ORDER_MAP = {
    "newest": "newest_first",
    "newest_first": "newest_first",
    "relevance": "relevance",
    "price_low": "price_low_to_high",
    "price_low_to_high": "price_low_to_high",
    "price_high": "price_high_to_low",
    "price_high_to_low": "price_high_to_low",
}

CONDITION_IDS = {
    "new_with_tags": "6",
    "new": "6",
    "new_without_tags": "1",
    "very_good": "2",
    "good": "3",
    "satisfactory": "4",
    "neuf_avec_étiquette": "6",
    "neuf_sans_étiquette": "1",
    "très_bon_état": "2",
    "bon_état": "3",
    "satisfaisant": "4",
}


def _terms(value: str) -> set[str]:
    text = unicodedata.normalize("NFKD", value.casefold())
    text = "".join(char for char in text if not unicodedata.combining(char))
    return set(re.findall(r"[^\W_]+", text))


def _pick(item: dict[str, Any], fields: str | None) -> dict[str, Any]:
    """Keep only requested comma-separated fields (always preserving `id` if present)."""
    if not fields:
        return item
    names = {f.strip() for f in fields.split(",") if f.strip()}
    if not names:
        return item
    wanted = names | {"id"}
    return {k: v for k, v in item.items() if k in wanted}


class VintedError(RuntimeError):
    def __init__(self, message: str, *, code: str = "upstream_format", status: int = 502, retry_after: int | None = None):
        super().__init__(message)
        self.code = code
        self.status = status
        self.retry_after = retry_after


class VintedClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._client: httpx.AsyncClient | None = None
        self._proxy_until = 0.0
        self._slots = asyncio.Semaphore(settings.vinted_max_concurrency)
        self._pool = ProxyPool(settings.proxy_lines(), min_gap=settings.vinted_proxy_line_gap,
                               rest=settings.vinted_proxy_rest, sticky_ttl=settings.vinted_proxy_sticky_ttl,
                               max_wait=settings.vinted_proxy_max_wait)
        self._line_clients: dict[str, httpx.AsyncClient] = {}
        self._dns: dict[str, tuple[float, str]] = {}
        self._inflight = 0
        self._gone: OrderedDict[tuple, float] = OrderedDict()
        # id -> "/items/<id>-<slug>" seen in search results: asking the slug path directly skips a 307 hop.
        self._item_paths: OrderedDict[tuple, str] = OrderedDict()
        self._fresh_variant = 0
        self._traffic = {"requests": 0, "wire_bytes": 0, "uncompressed": 0, "line_switches": 0, "early_stops": 0, "cache_hits": 0}
        self._lock = asyncio.Lock()
        self._last_request = 0.0
        # Separate LRU caches so bursts of searches never evict 15-min item details or 1-hour brand/catalog trees.
        self._caches: dict[str, OrderedDict[tuple, tuple[float, Any]]] = {
            "search": OrderedDict(),
            "item": OrderedDict(),
            "reference": OrderedDict(),
        }
        self._cache_limits: dict[str, int] = {
            "search": settings.vinted_search_cache_max_entries,
            "item": settings.vinted_item_cache_max_entries,
            "reference": settings.vinted_reference_cache_max_entries,
        }
        self._pending: dict[tuple, asyncio.Task] = {}
        self._cooldown: dict[str, float] = {}
        self._last_success_at: str | None = None
        self._last_error: str | None = None

    def health_status(self) -> dict[str, Any]:
        return {
            "status": "up",
            "started": self._client is not None,
            "last_success_at": self._last_success_at,
            "last_error": self._last_error,
            "traffic": dict(self._traffic),
            "cache": {name: len(bucket) for name, bucket in self._caches.items()},
            "proxy_pool": self._pool.stats(),
        }

    def _make_client(self, proxy: str | None = None) -> httpx.AsyncClient:
        # One long-lived HTTP/2 connection per line: cookies and the TLS session are reused, and on a
        # rotating gateway the exit IP stays stable until we deliberately switch line.
        # "br, gzip" matters: Vinted answers HTML pages in gzip, and "br" alone gets an uncompressed 3.7 MB page.
        return httpx.AsyncClient(
            http2=True,
            timeout=httpx.Timeout(self.settings.vinted_timeout, connect=min(4, self.settings.vinted_timeout)),
            limits=httpx.Limits(max_connections=2, max_keepalive_connections=2),
            headers={
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "fr-FR,fr;q=0.9,en;q=0.8",
                "Accept-Encoding": "br, gzip",
            },
            proxy=proxy,
        )

    async def start(self) -> None:
        self._base_url(None)
        self._client = self._make_client()

    def _use_proxy(self) -> bool:
        return bool(self._pool) and (self.settings.vinted_proxy_always or time.monotonic() < self._proxy_until)

    def _retire(self, client: httpx.AsyncClient) -> None:
        # Close later: a parallel request may still be reading from this connection.
        loop = asyncio.get_running_loop()
        loop.call_later(30, lambda: loop.create_task(client.aclose()))

    async def _resolved(self, line: str) -> str:
        """Proxy URL with its host replaced by a cached IPv4: no DNS lookup on the hot path."""
        parts = urlsplit(line)
        host = parts.hostname
        if not host or not self.settings.proxy_dns_ttl or host.replace(".", "").isdigit():
            return line
        cached = self._dns.get(host)
        if cached and cached[0] > time.monotonic():
            ip = cached[1]
        else:
            try:
                infos = await asyncio.wait_for(
                    asyncio.get_running_loop().getaddrinfo(
                        host, parts.port or 80, family=socket.AF_INET, type=socket.SOCK_STREAM
                    ),
                    timeout=4,
                )
                ip = infos[0][4][0]
                self._dns[host] = (time.monotonic() + self.settings.proxy_dns_ttl, ip)
            except Exception:
                if not cached:
                    return line
                ip = cached[1]  # stale beats a failing resolver
        netloc = parts.netloc.rsplit("@", 1)
        hostport = f"{ip}:{parts.port}" if parts.port else ip
        return urlunsplit(parts._replace(netloc=f"{netloc[0]}@{hostport}" if len(netloc) == 2 else hostport))

    async def _pick_client(self, *, avoid: set[str] | None = None) -> tuple[httpx.AsyncClient, str | None]:
        """Direct client, or the proxy line idle the longest (waiting if every IP was used too recently)."""
        if not self._use_proxy():
            return self._client, None
        line, wait = self._pool.acquire(avoid=avoid)
        if wait > 0:
            await asyncio.sleep(wait)
        client = self._line_clients.get(line)
        if client is not None and self._pool.session_expired(line):
            # The sticky session is over and the provider assigns a new IP: drop cookies minted on the old one.
            self._retire(self._line_clients.pop(line))
            client = None
        if client is None:
            client = self._line_clients[line] = self._make_client(await self._resolved(line))
        return client, line

    def _can_hedge(self) -> bool:
        """True when a slow proxy GET may safely be hedged onto another exit IP."""
        if not self.settings.hedge_after or not self._use_proxy() or len(self._pool) < 2:
            return False
        max_inflight = min(6, self.settings.vinted_max_concurrency - 1)
        if max_inflight < 1 or self._inflight > max_inflight:
            return False
        stats = self._pool.stats()
        return stats["lines"] - stats["resting"] >= 2

    def _rest_line(self, line: str, reason: str) -> None:
        self._pool.rest(line)
        client = self._line_clients.pop(line, None)
        if client is not None:
            self._retire(client)
        self._traffic["line_switches"] += 1
        logger.warning("vinted: %s on %s, line rested (%d/%d resting, %d saturated)", reason, line_label(line),
                       self._pool.stats()["resting"], len(self._pool), self._pool.saturated)

    def _enter_proxy_mode(self) -> bool:
        """After a direct 403, use the proxy for the cooldown window. False if no proxy is configured."""
        if not self._pool:
            return False
        already = time.monotonic() < self._proxy_until
        self._proxy_until = time.monotonic() + self.settings.vinted_proxy_cooldown
        if not already:
            logger.warning("vinted: 403 on direct IP, switching to proxy for %.0f s", self.settings.vinted_proxy_cooldown)
        return True

    async def close(self) -> None:
        pending = list(self._pending.values())
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        for bucket in self._caches.values():
            bucket.clear()
        if self._client:
            await self._client.aclose()
            self._client = None
        for client in list(self._line_clients.values()):
            await client.aclose()
        self._line_clients.clear()

    def _domain_key(self, domain: str | None) -> str:
        key = (domain or self.settings.default_domain).lower().strip()
        key = key.removeprefix("https://").removeprefix("http://")
        key = key.removeprefix("www.").removeprefix("vinted.")
        if key not in DOMAIN_HOSTS:
            raise VintedError("Domaine Vinted non pris en charge : utiliser fr, de, it ou es.", code="invalid_domain", status=422)
        return key

    def _base_url(self, domain: str | None) -> str:
        return f"https://{DOMAIN_HOSTS[self._domain_key(domain)]}"

    async def _throttle(self) -> None:
        async with self._lock:
            wait_for = self.settings.vinted_min_interval - (time.monotonic() - self._last_request)
            if wait_for > 0:
                await asyncio.sleep(wait_for)
            self._last_request = time.monotonic()

    async def _request_page(
        self, base_url: str, path: str, params: tuple = (), *, stop_on_catalog_footer: bool = False
    ) -> tuple[bytes, str]:
        wait = self.settings.hedge_after
        if not wait or not self._use_proxy() or len(self._pool) < 2:
            return await self._fetch_page(base_url, path, params, stop_on_catalog_footer=stop_on_catalog_footer)
        first_ctx: dict[str, Any] = {}
        first = asyncio.create_task(
            self._fetch_page(base_url, path, params, stop_on_catalog_footer=stop_on_catalog_footer, ctx=first_ctx)
        )
        pending: set[asyncio.Task] = {first}
        try:
            done, pending = await asyncio.wait(pending, timeout=wait)
            if done:
                return await first
            if not first_ctx.get("line") or not self._can_hedge():
                return await first
            self._traffic["hedged"] = self._traffic.get("hedged", 0) + 1
            second = asyncio.create_task(
                self._fetch_page(
                    base_url,
                    path,
                    params,
                    stop_on_catalog_footer=stop_on_catalog_footer,
                    avoid={first_ctx["line"]},
                )
            )
            pending.add(second)
            error: BaseException | None = None
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    exc = task.exception()
                    if exc is None:
                        return task.result()
                    if isinstance(exc, VintedError) and exc.status < 500:
                        raise exc
                    error = error or exc
            assert error is not None
            raise error
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
                task.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def _fetch_page(
        self,
        base_url: str,
        path: str,
        params: tuple = (),
        *,
        stop_on_catalog_footer: bool = False,
        ctx: dict[str, Any] | None = None,
        avoid: set[str] | None = None,
    ) -> tuple[bytes, str]:
        if self._client is None:
            raise VintedError("Client Vinted indisponible.", code="unavailable", status=503)
        url = httpx.URL(f"{base_url}{path}", params=params) if params else httpx.URL(f"{base_url}{path}")
        expected_host = url.host
        original_url = url
        session_reset = False
        line_switched = False
        # One line for the whole logical request: redirect hops stay on the same IP and cookie jar.
        client, line = await self._pick_client(avoid=avoid)
        if ctx is not None:
            ctx["line"] = line
        attempt_started = time.monotonic()
        for attempt in range(2):
            try:
                for _ in range(4):
                    if line is None:
                        # Direct mode only: with the proxy pool, pacing is per IP (the pool waits by itself),
                        # a global spacing would just serialize parallel calls and blow the deadline.
                        await self._throttle()
                    retry_after = math.ceil(self._cooldown.get(base_url, 0) - time.monotonic())
                    if retry_after > 0:
                        raise VintedError("Vinted demande de ralentir.", code="rate_limited", status=503, retry_after=retry_after)
                    async with self._slots:
                        self._inflight += 1
                        try:
                            started = attempt_started = time.monotonic()
                            async with client.stream("GET", url) as response:
                                try:
                                    status = response.status_code
                                    if response.has_redirect_location:
                                        dest = url.join(response.headers["location"])
                                        if dest.path.startswith("/session-refresh") and not session_reset:
                                            # Stale session cookies: drop them and retry the original URL once.
                                            session_reset = True
                                            client.cookies.clear()
                                            url = original_url
                                            continue
                                        if dest.scheme != "https" or dest.host != expected_host or dest.port not in (None, 443):
                                            raise VintedError("Redirection Vinted inattendue.", code="upstream_format")
                                        url = dest
                                        continue
                                    if status == 404 or status == 410:
                                        raise VintedError("Annonce introuvable ou retirée." if path.startswith("/items/") else "Catalogue Vinted introuvable.",
                                                          code="item_not_found" if path.startswith("/items/") else "upstream_format",
                                                          status=404 if path.startswith("/items/") else 502)
                                    if status in (401, 403, 429):
                                        if line is None and status != 429 and self._enter_proxy_mode():
                                            client, line = await self._pick_client()
                                            if ctx is not None:
                                                ctx["line"] = line
                                            continue
                                        if line is not None and not line_switched:
                                            # Rest this line and retry once on another IP with its own cookie jar (the
                                            # session is rebuilt by the page itself: no homepage bootstrap). Never a burst.
                                            line_switched = True
                                            self._rest_line(line, f"HTTP {status}")
                                            await asyncio.sleep(1.0)
                                            client, line = await self._pick_client()
                                            if ctx is not None:
                                                ctx["line"] = line
                                            url = original_url
                                            continue
                                        if status == 429:
                                            delay = response.headers.get("Retry-After", "")
                                            retry_after = max(1, min(int(delay), 600)) if re.fullmatch(r"[0-9]{1,9}", delay) else 30
                                            self._cooldown[base_url] = time.monotonic() + retry_after
                                            raise VintedError("Vinted demande de ralentir.", code="rate_limited", status=503, retry_after=retry_after)
                                        raise VintedError("Vinted refuse l’accès à la page publique.", code="upstream_access", status=503)
                                    if 500 <= status < 600:
                                        break
                                    if status != 200 or "text/html" not in response.headers.get("content-type", "").lower():
                                        raise VintedError("La réponse publique Vinted ne contient pas le HTML attendu.")
                                    body = bytearray()
                                    content_pos = -1
                                    early_stopped = False
                                    async for chunk in response.aiter_bytes():
                                        prev_len = len(body)
                                        body.extend(chunk)
                                        if len(body) > 8_000_000:
                                            raise VintedError("Page Vinted trop volumineuse.")
                                        if stop_on_catalog_footer:
                                            # On /catalog, filters, all 96 item cards and pagination sit in the
                                            # first ~19% before <footer>; the remaining ~81% is React hydration JS.
                                            # Safety guard: only cut on a <footer> that appears AFTER catalog content.
                                            window_start = max(0, prev_len - 32)
                                            window = body[window_start:]
                                            if content_pos == -1:
                                                for marker in (b"product-item-id-", b"search-empty-state"):
                                                    pos = window.find(marker)
                                                    if pos != -1:
                                                        content_pos = window_start + pos
                                                        break
                                            if content_pos != -1:
                                                footer_pos = window.find(b"<footer", max(0, content_pos - window_start))
                                                if footer_pos != -1:
                                                    early_stopped = True
                                                    break
                                    self._traffic["requests"] += 1
                                    self._traffic["wire_bytes"] += response.num_bytes_downloaded
                                    if early_stopped:
                                        self._traffic["early_stops"] += 1
                                    if not response.headers.get("content-encoding"):
                                        self._traffic["uncompressed"] += 1
                                        logger.warning("vinted: uncompressed response for %s (%d bytes)", url.path, response.num_bytes_downloaded)
                                    if line is not None:
                                        elapsed = time.monotonic() - started
                                        if elapsed > 6.0:
                                            self._pool.rest(line, seconds=45.0)  # a slow IP: let others take over for a while
                                        else:
                                            self._pool.ok(line)
                                    return bytes(body), str(response.url)
                                finally:
                                    log_traffic("vinted", self._traffic_kind(url.path), response.status_code,
                                                response.num_bytes_downloaded, enc=response.headers.get("content-encoding"),
                                                via=line_label(line), ms=(time.monotonic() - started) * 1000)
                        finally:
                            self._inflight -= 1
                else:
                    raise VintedError("Trop de redirections Vinted.")
            except httpx.TimeoutException:
                self._log_failure(url, line, "timeout", attempt_started)
                if line is not None:
                    self._rest_line(line, "timeout")
                if attempt:
                    raise VintedError("Vinted ne répond pas à temps.", code="upstream_timeout", status=504) from None
            except (httpx.HTTPError, ssl.SSLError, OSError, ValueError) as exc:
                if isinstance(exc, ValueError) and "semaphore" not in str(exc):
                    raise
                # A broken proxy session (e.g. a plain-text error page where TLS was expected, or an
                # h2 connection left inconsistent by a cancelled request) shows up as an SSL/connection
                # error: rest that line and drop its connection, the retry below takes another IP.
                self._log_failure(url, line, "error", attempt_started)
                if line is not None:
                    stale = self._line_clients.pop(line, None)
                    if stale is not None:
                        self._retire(stale)
                    self._rest_line(line, type(exc).__name__)
                if attempt:
                    raise VintedError("Connexion à Vinted indisponible.", code="upstream_unavailable", status=503) from None
            if not attempt:
                await asyncio.sleep(0.25)
                # Retry on a fresh line: the first one was slow or broken.
                client, line = await self._pick_client()
                if ctx is not None:
                    ctx["line"] = line
                url = original_url
                attempt_started = time.monotonic()
        raise VintedError("Vinted est temporairement indisponible.", code="upstream_unavailable", status=503)

    def _remember_item_paths(self, base_url: str, rows: list[dict]) -> None:
        for row in rows:
            item_path = urlsplit(row.get("url") or "").path.rstrip("/")
            if row.get("id") and re.fullmatch(rf"/items/{row['id']}-[^/]+", item_path):
                self._item_paths[(base_url, row["id"])] = item_path
                self._item_paths.move_to_end((base_url, row["id"]))
        while len(self._item_paths) > 20000:
            self._item_paths.popitem(last=False)

    def _log_failure(self, url: httpx.URL, line: str | None, status: str, started: float) -> None:
        log_traffic("vinted", self._traffic_kind(url.path), status, 0, via=line_label(line),
                    ms=(time.monotonic() - started) * 1000)

    @staticmethod
    def _traffic_kind(path: str) -> str:
        if path.startswith("/catalog"):
            return "search"
        if path.startswith("/items/"):
            return "item"
        if path.startswith("/brands"):
            return "reference"
        if path.startswith("/session-refresh"):
            return "session"
        return "other"

    @staticmethod
    def _cache_bucket(key: tuple) -> str:
        return {"search": "search", "item": "item"}.get(key[0], "reference")

    async def _cached(self, key: tuple, loader, *, ttl: float | None = None, force: bool = False):
        bucket_name = self._cache_bucket(key)
        bucket = self._caches[bucket_name]
        now = time.monotonic()
        cached = bucket.get(key)
        if cached and cached[0] > now and not force:
            bucket.move_to_end(key)
            self._traffic["cache_hits"] += 1
            log_traffic("vinted", bucket_name, "cache", 0)
            return cached[1]
        if key not in self._pending:
            if len(self._pending) >= self.settings.vinted_max_pending:
                raise VintedError("Trop de requêtes Vinted en cours.", code="busy", status=503, retry_after=2)

            async def load():
                try:
                    async with asyncio.timeout(self.settings.vinted_deadline):
                        result = await loader()
                except TimeoutError:
                    self._last_error = "upstream_timeout"
                    raise VintedError("Délai maximal de recherche Vinted dépassé.", code="upstream_timeout", status=504) from None
                except VintedError as exc:
                    if exc.status >= 500:
                        self._last_error = exc.code
                    raise
                else:
                    self._last_success_at = datetime.now(UTC).isoformat(timespec="seconds")
                    self._last_error = None
                    cache_ttl = self.settings.vinted_cache_ttl if ttl is None else ttl
                    if cache_ttl and self.settings.vinted_cache_ttl:
                        bucket[key] = (time.monotonic() + cache_ttl, result)
                        bucket.move_to_end(key)
                        limit = self._cache_limits[bucket_name]
                        while len(bucket) > limit:
                            bucket.popitem(last=False)
                    return result
                finally:
                    self._pending.pop(key, None)

            task = self._pending[key] = asyncio.create_task(load())
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(self._pending[key])

    async def brands(self, *, query: str, limit: int = 20, domain: str | None = None) -> dict[str, Any]:
        needle = fold(query)
        if not needle:
            raise VintedError("Fournir un début de nom de marque.", code="invalid_filter", status=422)
        base_url = self._base_url(domain)
        letter = needle[0].upper()
        path = f"/brands/by_letter/{letter}" if "A" <= letter <= "Z" else "/brands"

        async def load():
            body, final_url = await self._request_page(base_url, path)
            if urlsplit(final_url).path.rstrip("/") != path:
                raise VintedError("La page renvoyée n’est pas l’annuaire de marques attendu.")
            rows = await asyncio.to_thread(parse_brands, body, base_url)
            if not rows:
                raise VintedError("Impossible de lire l’annuaire public des marques Vinted.")
            return rows, datetime.now(UTC).isoformat(timespec="seconds")

        rows, observed = await self._cached(("brands", base_url, path), load, ttl=self.settings.vinted_reference_cache_ttl)
        matches = [row for row in rows if fold(row["name"]).startswith(needle)]
        matches.sort(key=lambda row: (fold(row["name"]) != needle, fold(row["name"]), row["id"]))
        return {"brands": matches[:limit], "count": len(matches[:limit]), "has_more": len(matches) > limit,
                "source": "public_brand_directory", "observed_at": observed}

    async def _catalog_data(self, domain: str | None) -> tuple[dict[int, dict], str]:
        base_url = self._base_url(domain)

        async def load():
            body, final_url = await self._request_page(base_url, "/catalog")
            if urlsplit(final_url).path.rstrip("/") != "/catalog":
                raise VintedError("La page renvoyée n’est pas le catalogue attendu.")
            data = await asyncio.to_thread(parse_catalogs, body)
            if not data:
                raise VintedError("Impossible de lire les catégories publiques Vinted.")
            return data, datetime.now(UTC).isoformat(timespec="seconds")

        return await self._cached(("catalogs", base_url), load, ttl=self.settings.vinted_reference_cache_ttl)

    async def catalogs(self, *, query: str | None = None, parent_id: int | None = None,
                       limit: int = 20, domain: str | None = None) -> dict[str, Any]:
        needle = set(fold(query or "").split())
        if query is not None and not needle:
            raise VintedError("Fournir un nom de catégorie.", code="invalid_filter", status=422)
        data, observed = await self._catalog_data(domain)
        if parent_id is not None and parent_id not in data:
            raise VintedError("Catégorie parente inconnue.", code="invalid_filter", status=422)
        matches = []
        for row in data.values():
            path = ancestry(data, row["id"])
            if not path:
                continue
            if parent_id is not None and parent_id not in [node["id"] for node in path[:-1]]:
                continue
            if not needle and parent_id is None and len(path) > 1:
                continue
            names = [node["name"] for node in path]
            if needle <= set(fold(" ".join(names)).split()):
                matches.append({**row, "path": names})
        matches.sort(key=lambda row: (not needle <= set(fold(row["name"]).split()), len(row["path"]), fold(row["name"]), row["id"]))
        return {"catalogs": matches[:limit], "count": len(matches[:limit]), "has_more": len(matches) > limit,
                "source": "public_catalog_tree", "observed_at": observed}

    async def sizes(self, *, catalog: int, query: str | None = None, domain: str | None = None) -> dict[str, Any]:
        data, observed = await self._catalog_data(domain)
        if catalog not in data:
            raise VintedError("Catégorie inconnue.", code="invalid_filter", status=422)
        path = ancestry(data, catalog)
        group = size_group(path)
        if group is None:
            raise VintedError("Préciser une catégorie de vêtements ou chaussures homme ou femme ; ce rayon n’a pas de table de tailles commune prise en charge.", code="unresolved_size", status=422)
        return {"sizes": size_options(group, query), "catalog": catalog, "path": [row["name"] for row in path],
                "group_id": group, "coverage": "common_sizes", "source": "verified_reference",
                "taxonomy_observed_at": observed}

    async def search(self, **kwargs: Any) -> dict[str, Any]:
        include_delivery = bool(kwargs.pop("include_delivery", False))
        fields = kwargs.pop("fields", None)
        domain = kwargs.get("domain")
        try:
            async with asyncio.timeout(self.settings.vinted_deadline):
                result = await self._search(**kwargs)
        except TimeoutError:
            self._last_error = "upstream_timeout"
            raise VintedError("Délai maximal de recherche Vinted dépassé.", code="upstream_timeout", status=504) from None
        if include_delivery:
            await self._add_delivery(result, domain)
        if fields:
            result["items"] = [_pick(item, fields) for item in result["items"]]
        return result

    MAX_CATALOG_PAGE = 10
    DELIVERY_LOOKUP_LIMIT = 10
    MAX_BATCH_ITEMS = 20
    BATCH_CONCURRENCY = 4
    FRESH_VARIANTS = ((("price_from", "0"),), (("price_to", "100000"),), (("price_from", "0"), ("price_to", "100000")))

    async def _add_delivery(self, result: dict[str, Any], domain: str | None) -> None:
        """Fill shipping_price / final_price from each item page (the catalog card has no delivery price)."""
        items = result.get("items") or []
        warnings = result.setdefault("warnings", [])
        if len(items) > self.DELIVERY_LOOKUP_LIMIT:
            warnings.append(f"Livraison calculée pour les {self.DELIVERY_LOOKUP_LIMIT} premières annonces seulement ; utiliser /item pour les autres.")
        failed = 0

        async def fill(entry: dict[str, Any]) -> bool:
            try:
                detail = (await self.item(entry["id"], domain=domain))["item"]
            except VintedError:
                return False
            for key in ("shipping_price", "shipping_text", "final_price", "final_price_note"):
                if detail.get(key) is not None:
                    entry[key] = detail[key]
            return True

        try:
            async with asyncio.timeout(self.settings.vinted_deadline * 2):
                # In parallel: with the proxy pool each item page goes out on its own IP.
                results = await asyncio.gather(*(fill(entry) for entry in items[: self.DELIVERY_LOOKUP_LIMIT]))
            failed = results.count(False)
        except TimeoutError:
            warnings.append("Délai dépassé : livraison non calculée pour toutes les annonces ; utiliser /item pour les autres.")
        no_price = sum(1 for entry in items[: self.DELIVERY_LOOKUP_LIMIT] if entry.get("final_price") is None) - failed
        if no_price > 0:
            warnings.append(f"{no_price} annonce(s) sans prix de livraison publié (livraison non proposée vers ce pays, "
                            "souvent des annonces d'un autre pays) : final_price absent, ne pas les présenter comme livrables.")
        if failed:
            warnings.append(f"Livraison introuvable pour {failed} annonce(s) ; final_price absent, utiliser /item.")
        if not warnings:
            result.pop("warnings", None)

    async def _search(
        self, *, query: str | None = None, match_terms: str | None = None, exclude_terms: str | None = None,
        brand: str | None = None, size: str | None = None, size_label: str | None = None,
        condition: str | None = None, price_min: float | None = None, price_max: float | None = None,
        catalog: str | None = None, order: str = "newest", domain: str | None = None, per_page: int = 20,
        page: int = 1, include_photo: bool = False, include_seller: bool = False, raw: bool = False,
        fresh: bool = False, price_server: bool = False,
    ) -> dict[str, Any]:
        base_url = self._base_url(domain)
        if page > self.MAX_CATALOG_PAGE:
            raise VintedError(
                f"Vinted limite chaque recherche à {self.MAX_CATALOG_PAGE} pages ({self.MAX_CATALOG_PAGE * 96} annonces). "
                "Découpe la recherche par marque (brand), catégorie (catalog), taille, état (condition) ou, avec "
                "price_server=true, par tranche de prix.", code="page_limit", status=422)
        if order not in ORDER_MAP:
            raise VintedError("Tri inconnu : utiliser newest, relevance, price_low ou price_high.", code="invalid_filter", status=422)
        prices = [p for p in (price_min, price_max) if p is not None]
        if any(not math.isfinite(p) or p < 0 for p in prices) or (len(prices) == 2 and prices[0] > prices[1]):
            raise VintedError("Fourchette de prix invalide.", code="invalid_filter", status=422)
        if size_label is not None:
            if size is not None or not catalog:
                raise VintedError("size_label exige catalog et ne se combine pas avec size.", code="invalid_filter", status=422)
            ids = catalog.split(",")
            if not 1 <= len(ids) <= 12 or not all(re.fullmatch(r"[1-9][0-9]{0,9}", value.strip()) for value in ids):
                raise VintedError("Identifiants de catégorie invalides.", code="invalid_filter", status=422)
            resolved = set()
            for value in ids:
                result = await self.sizes(catalog=int(value), query=size_label, domain=domain)
                if len(result["sizes"]) != 1:
                    raise VintedError("Taille commune inconnue dans ce rayon ; consulter /sizes ou utiliser size avec un ID.", code="unresolved_size", status=422)
                resolved.add(result["sizes"][0]["id"])
            if len(resolved) != 1:
                raise VintedError("Les catégories demandées correspondent à des systèmes de tailles différents. Utiliser des ID explicites.", code="unresolved_size", status=422)
            size = str(resolved.pop())
        params: list[tuple[str, Any]] = [("page", page), ("order", ORDER_MAP[order])]
        expected = set()
        search_text = " ".join(" ".join(part.split()) for part in (query, None if self._is_ids(brand) else brand) if part and part.strip())
        if search_text:
            params.append(("search_text", search_text))
            expected.add(f"query-{search_text}")
        # Prices are filtered locally, never sent to Vinted: the upstream URL (and so Vinted's and our cache
        # entry) stays the same whatever the budget.
        for endpoint_name, chip, price in (("price_from", "priceFrom", price_min), ("price_to", "priceTo", price_max)):
            if price is None:
                continue
            value = f"{price:.2f}".rstrip("0").rstrip(".")
            if float(value) != price:
                raise VintedError("Utiliser des prix avec au plus deux décimales.", code="invalid_filter", status=422)
            if price_server and not (endpoint_name == "price_from" and price == 0):
                # Opt-in: lets Vinted apply the budget, so a narrow price band is not cut by the 10-page cap.
                params.append((endpoint_name, value))
                expected.add(f"{chip}-{value}")
        for endpoint_name, chip, value in (
            ("catalog[]", "catalogIds", catalog), ("brand_ids[]", "brandIds", brand if self._is_ids(brand) else None),
            ("size_ids[]", "sizeIds", size),
        ):
            if value is None:
                continue
            parts = [part.strip() for part in value.split(",")]
            if not 1 <= len(parts) <= 12 or not all(re.fullmatch(r"[1-9][0-9]{0,9}", part) for part in parts):
                raise VintedError(f"Identifiants invalides pour {chip}.", code="invalid_filter", status=422)
            for part in sorted(set(parts)):
                params.append((endpoint_name, part))
                expected.add(f"{chip}-{part}")
        if condition is not None:
            status_ids = [self._condition_to_id(part) for part in condition.split(",")]
            if not 1 <= len(status_ids) <= 12 or any(status_id not in CONDITION_IDS.values() for status_id in status_ids):
                raise VintedError("États inconnus : utiliser new, new_without_tags, very_good, good ou satisfactory, séparés par virgules.", code="invalid_filter", status=422)
            for status_id in sorted(set(status_ids)):
                params.append(("status_ids[]", status_id))
                expected.add(f"statusIds-{status_id}")

        upstream = list(params)
        if fresh:
            # Vinted caches a search ~120 s on its normalized filters, whatever the IP. A neutral variant
            # (same ads, different cache key) is the only way to get a newer page inside that window.
            variant = self.FRESH_VARIANTS[self._fresh_variant % len(self.FRESH_VARIANTS)]
            self._fresh_variant += 1
            upstream.extend(variant)

        async def load():
            html, final_url = await self._request_page(base_url, "/catalog", tuple(upstream), stop_on_catalog_footer=True)
            if urlsplit(final_url).path.rstrip("/") != "/catalog":
                raise VintedError("La page renvoyée n’est pas le catalogue Vinted.")
            rows, empty, more, selected = await asyncio.to_thread(parse_catalog, html, base_url)
            self._remember_item_paths(base_url, rows)
            if not rows and not empty:
                raise VintedError("Impossible de lire les annonces du catalogue Vinted.")
            if expected - selected:
                raise VintedError(
                    "Vinted n’a pas confirmé un ou plusieurs filtres. Vérifier les ID et leur compatibilité avec la catégorie.",
                    code="unconfirmed_filters", status=422,
                )
            return rows, more, datetime.now(UTC).isoformat(timespec="seconds")

        rows, more, observed_at = await self._cached(("search", base_url, *params), load, force=fresh)
        eligible = [r for r in rows if (price_min is None or r["price"] >= price_min) and (price_max is None or r["price"] <= price_max)]
        warnings = []
        if len(rows) != len(eligible):
            warnings.append("Annonces hors budget retirées.")
        if match_terms:
            required = _terms(match_terms)
            matched = [row for row in eligible if required <= _terms(f"{row['title']} {row.get('brand') or ''}")]
            if len(matched) != len(eligible):
                warnings.append(f"{len(eligible) - len(matched)} annonces écartées : termes du modèle absents du titre ou de la marque.")
            eligible = matched
        if exclude_terms:
            forbidden = _terms(exclude_terms)
            retained = [row for row in eligible if not forbidden.intersection(_terms(f"{row['title']} {row.get('brand') or ''}"))]
            if len(retained) != len(eligible):
                warnings.append(f"{len(eligible) - len(retained)} annonces écartées : mots exclus présents dans le titre ou la marque.")
            eligible = retained
        items = eligible[:per_page]
        if more and page >= self.MAX_CATALOG_PAGE:
            warnings.append(f"Plafond Vinted atteint : {self.MAX_CATALOG_PAGE} pages par recherche. Il existe d'autres "
                            "annonces : découpe par marque, catégorie, taille ou état pour les atteindre.")
        if include_seller:
            warnings.append("Les données vendeur se trouvent dans la fiche, quand elles sont publiques.")
        result = {
            "items": [
                self._normalize_item(row, include_photo=include_photo).model_dump(exclude_none=True)
                for row in items
            ],
            "source": "public_catalog",
            "observed_at": observed_at,
            "pagination": {"page": page, "per_page": per_page, "count": len(items),
                           "page_count_observed": len(eligible),
                           "has_next_page": more and page < self.MAX_CATALOG_PAGE},
        }
        if warnings:
            result["warnings"] = warnings
        if raw:
            result["raw"] = {"items": items}
        if size_label is not None:
            result["resolved_filters"] = {"size": size}
        return result

    async def item(
        self, item_id: int, *, domain: str | None = None, include_photo: bool = False,
        include_seller: bool = False, raw: bool = False, item_path: str | None = None,
    ) -> dict[str, Any]:
        base_url = self._base_url(domain)
        gone_key = (base_url, item_id)
        if gone_key in self._gone:
            raise VintedError("Annonce introuvable ou retirée.", code="item_not_found", status=404)

        async def load():
            html, final_url = await self._request_page(
                base_url, item_path or self._item_paths.get((base_url, item_id)) or f"/items/{item_id}")
            self._remember_item_paths(base_url, [{"id": item_id, "url": final_url}])
            parsed = await asyncio.to_thread(self._parse_item_page, html.decode("utf-8", errors="replace"), final_url)
            if parsed.get("id") != item_id or not parsed.get("title") or self._money(parsed.get("price"))[0] is None:
                raise VintedError("Vinted n’a pas renvoyé une fiche article exploitable.")
            return parsed, datetime.now(UTC).isoformat(timespec="seconds")

        try:
            parsed, observed_at = await self._cached(("item", base_url, item_id), load, ttl=self.settings.vinted_item_cache_ttl)
        except VintedError as exc:
            if exc.code == "item_not_found":
                # A 404 item is gone for good: remember it and never ask Vinted again.
                self._gone[gone_key] = time.time()
                if len(self._gone) > 20000:
                    self._gone.popitem(last=False)
            raise
        result = {
            "item": self._normalize_item(parsed, include_photo=include_photo, include_seller=include_seller).model_dump(exclude_none=True),
            "source": "item_page",
            "details_available": True,
            "observed_at": observed_at,
        }
        if raw:
            result["raw"] = parsed
        return result

    @staticmethod
    def _parse_item_url(url: str) -> tuple[int, str, str] | None:
        try:
            link = urlsplit(url)
        except ValueError:
            return None
        if link.scheme == "https" and link.netloc in {
            hostname for host in DOMAIN_HOSTS.values() for hostname in (host, host.removeprefix("www."))
        }:
            match = re.fullmatch(r"/items/([1-9][0-9]{0,17})(?:-[^/]{1,300})?/?", link.path)
            if match:
                return int(match[1]), link.netloc, link.path.rstrip("/")
        return None

    async def item_by_url(self, url: str, **kwargs: Any) -> dict[str, Any]:
        parsed = self._parse_item_url(url)
        if parsed is not None:
            item_id, netloc, item_path = parsed
            return await self.item(item_id, domain=netloc, item_path=item_path, **kwargs)
        raise VintedError("Utiliser un lien HTTPS vers une annonce Vinted (fr, de, it ou es).", code="invalid_item_url", status=422)

    async def items(
        self,
        ids: str | Sequence[int | str],
        *,
        domain: str | None = None,
        include_photo: bool = False,
        include_seller: bool = False,
        fields: str | None = None,
    ) -> dict[str, Any]:
        if isinstance(ids, str):
            raw_tokens = [part.strip() for part in ids.split(",") if part.strip()]
        else:
            raw_tokens = [str(part).strip() for part in ids if str(part).strip()]
        if not raw_tokens:
            raise VintedError("Fournir entre 1 et 20 identifiants numériques ou liens HTTPS d'annonces.", code="invalid_filter", status=422)
        if len(raw_tokens) > self.MAX_BATCH_ITEMS:
            raise VintedError(f"Maximum {self.MAX_BATCH_ITEMS} annonces par requête batch.", code="invalid_filter", status=422)
        if domain is not None:
            self._base_url(domain)

        specs: list[tuple[str, int, str | None, str | None]] = []
        seen: set[tuple[str, int]] = set()
        for token in raw_tokens:
            if re.fullmatch(r"[1-9][0-9]{0,17}", token):
                item_id = int(token)
                item_domain = domain
                item_path = None
                key = token
            else:
                parsed = self._parse_item_url(token)
                if parsed is None:
                    raise VintedError(
                        "Identifiant ou lien d'annonce Vinted invalide : utiliser un ID numérique ou un lien HTTPS (fr, de, it ou es).",
                        code="invalid_filter",
                        status=422,
                    )
                item_id, item_domain, item_path = parsed
                key = str(item_id)
            dedupe_key = (self._base_url(item_domain), item_id)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            specs.append((key, item_id, item_domain, item_path))

        sem = asyncio.Semaphore(self.BATCH_CONCURRENCY)

        async def fetch_one(spec: tuple[str, int, str | None, str | None]):
            key, item_id, item_domain, item_path = spec
            async with sem:
                try:
                    data = await self.item(
                        item_id,
                        domain=item_domain,
                        include_photo=include_photo,
                        include_seller=include_seller,
                        item_path=item_path,
                    )
                    return key, data["item"], data["observed_at"], None
                except VintedError as exc:
                    return key, None, None, {"code": exc.code, "error": str(exc)}

        results = await asyncio.gather(*(fetch_one(spec) for spec in specs))
        items_out: list[dict[str, Any]] = []
        errors_out: dict[str, dict[str, str]] = {}
        observed_times: list[str] = []
        for key, item_data, obs, err in results:
            if err is not None:
                errors_out[key] = err
            else:
                items_out.append(_pick(item_data, fields))
                if obs:
                    observed_times.append(obs)
        return {
            "items": items_out,
            "errors": errors_out,
            "count": len(items_out),
            "source": "item_page",
            "observed_at": min(observed_times) if observed_times else datetime.now(UTC).isoformat(timespec="seconds"),
        }

    batch_items = items

    def _parse_item_page(self, html: str, final_url: str) -> dict[str, Any]:
        structured = self._extract_product_json(html)
        offers = structured.get("offers") if isinstance(structured.get("offers"), dict) else {}
        brand = structured.get("brand") if isinstance(structured.get("brand"), dict) else {}

        price = offers.get("price")
        currency = offers.get("priceCurrency")
        total_price = self._parse_price_text(self._extract_testid_text(html, "total-combined-price"))
        item_price = price if price is not None else self._parse_price_text(self._extract_testid_text(html, "item-price"))
        title = structured.get("name") or self._extract_meta(html, "og:title")
        if title and title.endswith(" | Vinted"):
            title = title.removesuffix(" | Vinted")

        photos = self._extract_photo_urls(html)
        image = structured.get("image")
        if isinstance(image, list):
            image = next((url for url in image if isinstance(url, str)), None)
        if not isinstance(image, str):
            image = None
        seller = self._extract_seller(html)
        if seller and seller.get("id"):
            seller["profile_url"] = f"https://{urlsplit(final_url).netloc}/member/{seller['id']}"
        categories, category_ids = self._extract_breadcrumbs(html)
        color = self._extract_item_attribute(html, "item-attributes-color", "color") or structured.get("color")
        size = self._extract_item_attribute(html, "item-attributes-size", "size")
        if not size and 'item-attributes-size_familiar-link' in html:
            node = LexborHTMLParser(html).css_first('[data-testid="item-attributes-size_familiar-link"]')
            size = (node.text(separator=" ", strip=True) or None) if node else None
        upload_date = self._extract_item_attribute(html, "item-attributes-upload_date", "upload_date") or self._extract_added_at_text(html)
        shipping_text = self._extract_testid_text(html, "item-shipping-banner-price")
        favorite = self._extract_testid_text(html, "favourite-count-text")
        if favorite is None:
            # The page may have several galleries; only the actual button carries the accessible count.
            for tag in re.finditer(r'<button\b[^>]*data-testid="favourite-button"[^>]*>', html):
                count = re.search(r'aria-label="[^"0-9]*([0-9]+)[^"]*"', tag[0])
                if count:
                    favorite = count[1]
                    break
        favorite = re.sub(r"\s+", "", favorite or "")

        description = structured.get("description") or self._extract_meta(html, "description")
        return {
            "id": self._extract_item_id(final_url),
            "title": title,
            "description": description[:3000] if isinstance(description, str) else None,
            "brand": brand.get("name"),
            "brand_id": self._extract_brand_id(html),
            "size": size,
            "status": self._extract_item_attribute(html, "item-attributes-status", "status"),
            "price": {"amount": str(item_price), "currency_code": currency} if item_price is not None else None,
            "total_item_price": {"amount": str(total_price), "currency_code": currency} if total_price is not None else None,
            "shipping_price": self._parse_price_text(shipping_text),
            "shipping_text": shipping_text,
            "url": final_url,
            "photo": {"url": image or (photos[0] if photos else None)},
            "photos": photos[:12],
            "favorite_count": int(favorite) if favorite.isascii() and favorite.isdecimal() else None,
            "seller": seller,
            "category": " > ".join(categories) or structured.get("category") or None,
            "category_leaf": categories[-1] if categories else structured.get("category"),
            "categories": categories,
            "category_ids": category_ids,
            "color": color,
            "status_schema": offers.get("itemCondition"),
            "availability": offers.get("availability"),
            "upload_date": upload_date,
            "service_fee_included": self._extract_testid_text(html, "service-fee-included-title") is not None,
        }

    @staticmethod
    def _extract_product_json(html: str) -> dict[str, Any]:
        for match in re.finditer(r'''<script\b[^>]*\btype=["']application/ld\+json["'][^>]*>(.*?)</script>''', html, re.S | re.I):
            for text in (match.group(1), html_lib.unescape(match.group(1))):
                try:
                    data = json.loads(text)
                except json.JSONDecodeError:
                    continue
                break
            else:
                continue
            if isinstance(data, dict) and data.get("@type") == "Product":
                for name in ("name", "description", "color", "category"):
                    if isinstance(data.get(name), str):
                        data[name] = html_lib.unescape(data[name])
                return data
        return {}

    @staticmethod
    def _extract_meta(html: str, name: str) -> str | None:
        patterns = [
            rf'<meta name="{re.escape(name)}" content="([^"]*)"',
            rf'<meta property="{re.escape(name)}" content="([^"]*)"',
        ]
        for pattern in patterns:
            match = re.search(pattern, html)
            if match:
                return html_lib.unescape(match.group(1)).strip()
        return None

    @staticmethod
    def _extract_item_id(url: str) -> int | None:
        match = re.search(r"/items/(\d+)", url)
        return int(match.group(1)) if match else None

    @staticmethod
    def _extract_testid_text(html: str, testid: str) -> str | None:
        """Visible text of the element carrying data-testid, even when it sits in nested tags
        (Vinted now renders the price as <div data-testid=...><p>25,00 €</p></div>)."""
        match = re.search(rf'data-testid="{re.escape(testid)}"[^>]*>', html)
        if not match:
            return None
        chunk = html[match.end(): match.end() + 600]
        end = re.search(r"</(?:div|p|span|button|a|h[1-6]|li|dd|dt)>", chunk)
        text = re.sub(r"<[^>]+>", " ", chunk[: end.start()] if end else chunk)
        text = " ".join(html_lib.unescape(text).split())
        if not text:
            # Wrapper whose text lives in the next sibling element: read up to the matching close tag.
            text = " ".join(html_lib.unescape(re.sub(r"<[^>]+>", " ", chunk)).split())[:120]
        return text or None

    @staticmethod
    def _extract_item_attribute(html: str, testid: str, item_prop: str) -> str | None:
        pattern = rf'data-testid="{re.escape(testid)}".*?itemProp="{re.escape(item_prop)}".*?web_ui__Text__bold">([^<]+)'
        match = re.search(pattern, html, re.S)
        return html_lib.unescape(match.group(1)).strip() if match else None

    @staticmethod
    def _parse_price_text(value: str | None) -> float | None:
        if not value:
            return None
        if "€" in value or "EUR" in value:
            return euro_amount(value.replace("\\", "").strip())
        clean = re.sub(r"[^0-9,.]", "", value).replace(",", ".")
        try:
            return float(clean)
        except ValueError:
            return None

    @staticmethod
    def _extract_photo_urls(html: str) -> list[str]:
        urls = []
        for tag in re.findall(r"<img[^>]+>", html):
            if "item-photo-" not in tag:
                continue
            match = re.search(r'src="([^"]+)"', tag)
            if match:
                url = html_lib.unescape(match.group(1))
                if url not in urls:
                    urls.append(url)
        return urls

    @staticmethod
    def _extract_breadcrumbs(html: str) -> tuple[list[str], list[int]]:
        values: list[str] = []
        ids: list[int] = []
        for href, value in re.findall(r'<a href="/catalog/([^"]+)" itemProp="url"><span itemProp="title">(.*?)</span>', html):
            clean = html_lib.unescape(re.sub(r"<.*?>", "", value)).strip()
            if clean and clean not in values:
                values.append(clean)
            match = re.match(r"(\d+)", href)
            if match:
                catalog_id = int(match.group(1))
                if catalog_id not in ids:
                    ids.append(catalog_id)
        if not values and 'data-testid="breadcrumb"' in html:
            for node in LexborHTMLParser(html).css('a[data-testid="breadcrumb"]'):
                path = urlsplit(node.attributes.get("href", "")).path
                match = re.fullmatch(r"/catalog/([0-9]+)(?:-[^/]+)?", path)
                if match and int(match[1]) not in ids:
                    ids.append(int(match[1]))
                    values.append(node.text(separator=" ", strip=True))
        return values, ids

    @staticmethod
    def _extract_brand_id(html: str) -> int | None:
        match = re.search(r'href="/brand/(\d+)-', html)
        if not match:
            match = re.search(r"/brand/(\d+)-", html)
        return int(match.group(1)) if match else None

    @staticmethod
    def _extract_seller(html: str) -> dict[str, Any] | None:
        seller: dict[str, Any] = {}
        receiver_id = re.search(r"receiver_id=(\d+)", html)
        member_id = re.search(r'href="/member/(\d+)"', html)
        if receiver_id or member_id:
            seller["id"] = int((receiver_id or member_id).group(1))
        username = re.search(r'data-testid="profile-username"[^>]*>([^<]+)<', html)
        if username:
            seller["login"] = html_lib.unescape(username.group(1)).strip()
        if seller.get("id"):
            seller["profile_url"] = f"https://www.vinted.fr/member/{seller['id']}"
        location = re.search(r'data-testid="seller-location"[^>]*>([^<]+)<', html)
        if location:
            seller["location"] = html_lib.unescape(location.group(1)).strip()
        last_seen = re.search(r'data-testid="seller-last-logged-in"[^>]*>([^<]+)<', html)
        if last_seen:
            seller["last_seen"] = " ".join(html_lib.unescape(last_seen.group(1)).split())
        # `\s` must reach the regex engine as whitespace: the previous `\\s` matched a
        # literal backslash, so no rating was ever extracted.
        rating = re.search(r'aria-label="[^"]*noté\s+([0-9,.]+)\s+sur\s+5"', html)
        if rating:
            rating_number = VintedClient._parse_price_text(rating.group(1))
            if rating_number is not None and 0 <= rating_number <= 5:
                seller["rating"] = rating_number
        return seller or None

    @staticmethod
    def _extract_added_at_text(html: str) -> str | None:
        match = re.search(r">(Ajouté[^<]+)<", html)
        return html_lib.unescape(match.group(1)).strip() if match else None

    async def _fetch_domain_stats_pages(self, *, pages: int, **kwargs: Any) -> tuple[list[dict[str, Any]], list[str], int, list[str], dict[str, str] | None]:
        results = []
        unique: dict[Any, dict[str, Any]] = {}
        total_rows = 0
        for page in range(1, pages + 1):
            current = await self.search(page=page, **kwargs)
            results.append(current)
            total_rows += len(current["items"])
            for item in current["items"]:
                unique.setdefault(item["id"], item)
            if not current["pagination"]["has_next_page"]:
                break
        observed = [page["observed_at"] for page in results]
        warnings = [
            (f"Page {page['pagination']['page']} : {message}" if pages > 1 else message)
            for page in results for message in page.get("warnings", [])
        ]
        if total_rows > len(unique):
            warnings.append(f"{total_rows - len(unique)} annonces en doublon entre les pages ont été retirées.")
        return list(unique.values()), observed, len(results), warnings, results[0].get("resolved_filters")

    async def price_stats(
        self,
        *,
        include_comparables: bool = False,
        pages: int = 1,
        domains: str | None = None,
        **kwargs: Any,
    ) -> PriceStats:
        if not 1 <= pages <= 3:
            raise VintedError("pages doit être compris entre 1 et 3.", code="invalid_filter", status=422)
        kwargs["per_page"] = min(int(kwargs.pop("per_page", 96) or 96), 96)
        order = kwargs.get("order", "newest")

        if domains is None:
            try:
                async with asyncio.timeout(self.settings.vinted_deadline):
                    items_list, observed, pages_fetched, warnings, resolved_filters = await self._fetch_domain_stats_pages(
                        pages=pages, **kwargs
                    )
            except TimeoutError:
                self._last_error = "upstream_timeout"
                raise VintedError("Délai maximal de statistiques Vinted dépassé.", code="upstream_timeout", status=504) from None
            prices = [item["price"] for item in items_list if item.get("price") is not None]
            quartiles = statistics.quantiles(prices, n=4, method="inclusive") if len(prices) >= 4 else None
            if len(prices) < 10:
                warnings.append("Moins de 10 prix : estimation fragile.")
            if order in {"price_low", "price_low_to_high", "price_high", "price_high_to_low"}:
                warnings.append("Échantillon trié par prix : la médiane ne représente pas l’ensemble des annonces.")
            if kwargs.get("price_min") is not None or kwargs.get("price_max") is not None:
                warnings.append("La fourchette de prix demandée limite les résultats de cette comparaison.")
            sorted_items = sorted(items_list, key=lambda row: row["price"])
            comparables = [sorted_items[i] for i in sorted({0, len(sorted_items) // 4, len(sorted_items) // 2, len(sorted_items) * 3 // 4, len(sorted_items) - 1})] if sorted_items and include_comparables else []
            return PriceStats(
                count=len(prices),
                min=min(prices) if prices else None,
                max=max(prices) if prices else None,
                median=statistics.median(prices) if prices else None,
                q1=round(quartiles[0], 2) if quartiles else None,
                q3=round(quartiles[2], 2) if quartiles else None,
                currency="EUR" if prices else None,
                sample_size=len(items_list),
                order=order,
                observed_at=min(observed),
                observed_until=max(observed) if len(observed) > 1 else None,
                pages_requested=pages,
                pages_fetched=pages_fetched,
                comparables=comparables,
                warnings=warnings,
                resolved_filters=resolved_filters,
            )

        raw_domains = [part.strip() for part in domains.split(",") if part.strip()]
        if not raw_domains:
            raise VintedError("Fournir entre 1 et 5 domaines Vinted séparés par des virgules.", code="invalid_domain", status=422)
        if len(raw_domains) > 5:
            raise VintedError("Maximum 5 domaines Vinted par comparaison.", code="invalid_domain", status=422)
        domain_keys: list[str] = []
        for part in raw_domains:
            key = self._domain_key(part)
            if key not in domain_keys:
                domain_keys.append(key)

        kwargs.pop("domain", None)

        async def fetch_domain(dom: str):
            try:
                data = await self._fetch_domain_stats_pages(pages=pages, domain=dom, **kwargs)
                return dom, data, None
            except VintedError as exc:
                if exc.status < 500:
                    raise
                return dom, None, exc

        try:
            async with asyncio.timeout(self.settings.vinted_deadline):
                domain_results = await asyncio.gather(*(fetch_domain(dom) for dom in domain_keys))
        except TimeoutError:
            self._last_error = "upstream_timeout"
            raise VintedError("Délai maximal de statistiques Vinted dépassé.", code="upstream_timeout", status=504) from None

        if all(err is not None for _, _, err in domain_results):
            raise domain_results[0][2]

        by_domain: dict[str, DomainPriceStats] = {}
        unique_all: dict[Any, dict[str, Any]] = {}
        total_across = 0
        all_observed: list[str] = []
        total_pages_fetched = 0
        warnings = []
        resolved_filters = None

        for dom, data, err in domain_results:
            if err is not None:
                by_domain[dom] = DomainPriceStats(count=0, error=str(err))
                warnings.append(f"[{dom}] {err}")
                continue
            dom_items, dom_observed, dom_pages, dom_warnings, dom_resolved = data
            all_observed.extend(dom_observed)
            total_pages_fetched += dom_pages
            if resolved_filters is None and dom_resolved is not None:
                resolved_filters = dom_resolved
            for message in dom_warnings:
                warnings.append(f"[{dom}] {message}")
            dom_prices = [item["price"] for item in dom_items if item.get("price") is not None]
            dom_q = statistics.quantiles(dom_prices, n=4, method="inclusive") if len(dom_prices) >= 4 else None
            dom_currency = next((item.get("currency") for item in dom_items if item.get("currency")), "EUR" if dom_prices else None)
            by_domain[dom] = DomainPriceStats(
                count=len(dom_prices),
                min=min(dom_prices) if dom_prices else None,
                p25=round(dom_q[0], 2) if dom_q else None,
                median=statistics.median(dom_prices) if dom_prices else None,
                p75=round(dom_q[2], 2) if dom_q else None,
                max=max(dom_prices) if dom_prices else None,
                currency=dom_currency,
            )
            total_across += len(dom_items)
            for item in dom_items:
                unique_all.setdefault(item["id"], item)

        agg_items = list(unique_all.values())
        prices = [item["price"] for item in agg_items if item.get("price") is not None]
        quartiles = statistics.quantiles(prices, n=4, method="inclusive") if len(prices) >= 4 else None
        if total_across > len(unique_all):
            warnings.append(f"{total_across - len(unique_all)} annonces en doublon entre les marchés ont été retirées.")
        if len(prices) < 10:
            warnings.append("Moins de 10 prix : estimation fragile.")
        if order in {"price_low", "price_low_to_high", "price_high", "price_high_to_low"}:
            warnings.append("Échantillon trié par prix : la médiane ne représente pas l’ensemble des annonces.")
        if kwargs.get("price_min") is not None or kwargs.get("price_max") is not None:
            warnings.append("La fourchette de prix demandée limite les résultats de cette comparaison.")
        sorted_items = sorted(agg_items, key=lambda row: row["price"])
        comparables = [sorted_items[i] for i in sorted({0, len(sorted_items) // 4, len(sorted_items) // 2, len(sorted_items) * 3 // 4, len(sorted_items) - 1})] if sorted_items and include_comparables else []
        return PriceStats(
            count=len(prices),
            min=min(prices) if prices else None,
            max=max(prices) if prices else None,
            median=statistics.median(prices) if prices else None,
            q1=round(quartiles[0], 2) if quartiles else None,
            q3=round(quartiles[2], 2) if quartiles else None,
            currency="EUR" if prices else None,
            sample_size=len(agg_items),
            order=order,
            observed_at=min(all_observed),
            observed_until=max(all_observed) if len(all_observed) > 1 else None,
            pages_requested=pages,
            pages_fetched=total_pages_fetched,
            comparables=comparables,
            warnings=warnings,
            resolved_filters=resolved_filters,
            by_domain=by_domain,
        )

    @staticmethod
    def _is_ids(value: str | None) -> bool:
        if not value:
            return False
        return all(re.fullmatch(r"[0-9]+", part.strip()) for part in value.split(","))

    @staticmethod
    def _condition_to_id(condition: str | None) -> str | None:
        if not condition:
            return None
        clean = condition.lower().strip().replace(" ", "_").replace("-", "_")
        if clean.isdigit():
            return clean
        return CONDITION_IDS.get(clean)

    @staticmethod
    def _money(value: Any) -> tuple[float | None, str | None]:
        if isinstance(value, dict):
            amount = value.get("amount")
            if amount is None:
                amount = value.get("value")
            currency = value.get("currency_code") or value.get("currency")
        else:
            amount = value
            currency = None
        try:
            number = float(str(amount).replace(",", "."))
            return (number if math.isfinite(number) and number >= 0 else None, currency)
        except ValueError:
            return None, currency

    @staticmethod
    def _final_price(base: float | None, shipping: Any) -> float | None:
        """Article + buyer protection + delivery. None while the delivery price is unknown."""
        if base is None or isinstance(shipping, bool) or not isinstance(shipping, (int, float)):
            return None
        return round(base + shipping, 2)

    @staticmethod
    def _final_price_note(shipping: Any, shipping_text: Any) -> str | None:
        if not isinstance(shipping, (int, float)) or isinstance(shipping, bool):
            return None
        if isinstance(shipping_text, str) and "partir" in shipping_text.lower():
            return "Livraison au tarif « à partir de » : le port final dépend du mode choisi."
        return None

    def _normalize_item(
        self,
        item: dict[str, Any],
        *,
        include_photo: bool = False,
        include_seller: bool = False,
        include_raw: bool = False,
    ) -> SearchResult:
        price, currency = self._money(item.get("price"))
        total_price, total_currency = self._money(item.get("total_item_price"))
        photo = item.get("photo") or {}
        seller = item.get("user") or item.get("seller")
        brand = item.get("brand_title") or item.get("brand")
        if isinstance(brand, str):
            brand = brand.strip() or None
        return SearchResult(
            id=item.get("id"),
            title=item.get("title"),
            brand=brand,
            size=item.get("size_title") or item.get("size"),
            condition=item.get("status") or item.get("status_name"),
            description=item.get("description"),
            category=item.get("category"),
            category_leaf=item.get("category_leaf"),
            categories=item.get("categories"),
            category_ids=item.get("category_ids"),
            color=item.get("color"),
            brand_id=item.get("brand_id"),
            price=price,
            currency=currency or total_currency or item.get("currency"),
            total_item_price=total_price,
            shipping_price=item.get("shipping_price"),
            shipping_text=item.get("shipping_text"),
            final_price=self._final_price(total_price if total_price is not None else price, item.get("shipping_price")),
            final_price_note=self._final_price_note(item.get("shipping_price"), item.get("shipping_text")),
            favorite_count=item.get("favorite_count"),
            upload_date=item.get("upload_date"),
            availability=item.get("availability"),
            status_schema=item.get("status_schema") or item.get("item_condition_schema"),
            service_fee_included=item.get("service_fee_included"),
            url=item.get("url"),
            photo=photo.get("url") if include_photo and isinstance(photo, dict) else (photo if include_photo else None),
            photos=item.get("photos") if include_photo and isinstance(item.get("photos"), list) else None,
            seller=self._compact_seller(seller) if include_seller and isinstance(seller, dict) else None,
            raw=item if include_raw else None,
        )

    @staticmethod
    def _compact_seller(seller: dict[str, Any]) -> dict[str, Any]:
        return {
            key: value
            for key, value in {
                "id": seller.get("id"),
                "login": seller.get("login"),
                "profile_url": seller.get("profile_url"),
                "business": seller.get("business"),
                "location": seller.get("location"),
                "last_seen": seller.get("last_seen"),
                "rating": seller.get("rating"),
            }.items()
            if value is not None
        }
