"""Uber Eats client: the site's JSON RPC layer, a proxy pool, caches and the search features.

Everything ubereats.com shows comes from one RPC layer:
    POST https://www.ubereats.com/_p/api/<rpc>?localeCode=fr
    header x-csrf-token: x (any value; absent -> 403), browser TLS fingerprint (plain httpx -> 403)
    answer {"status": "success", "data": ...} or {"status": "failure", "data": {"message", "code"}} (HTTP 200!)
The delivery point travels in the `uev2.loc` cookie (url-quoted JSON, only latitude/longitude are read),
pickup in `uev2.diningMode=PICKUP`. Reverse engineering first published by omkarcloud/uber-eats-scraper (MIT).

Bandwidth (measured 2026-12 through a residential proxy, gzip on the wire):
    getFeedV1 without sort/filter   ~450 KB   home feed carousels: never sent, a sort is always set (~33 KB)
    getSearchFeedV1                  ~0.5 KB per store, honours pageSize
    getStoreV1                       60-90 KB  whole menu; cached 30 min, shared by every store endpoint
    getCatalogPresentationV2         ~16 KB    one grocery aisle page (60 products)
    getInStoreSearchV1               5-40 KB   search inside one store
    getMenuItemV1                    ~5 KB     options of one dish
    address / suggestions / popular  ~1-5 KB
Proxy lines are used stickily (warm TLS connection, no new CONNECT/handshake per call) and rotated
after `ROTATE_AFTER` calls, a refusal or the end of the sticky session.
"""

from __future__ import annotations

import asyncio
import json
import re
import logging
import math
import socket
import time
from collections import OrderedDict
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote, urlsplit, urlunsplit

from curl_cffi.requests import AsyncSession

from app import parsers as P
from app import refs
from app.config import Settings
from app.models import ItemSummary, parse_basket_items
from app.proxy_pool import ProxyPool, line_label
from app.traffic_log import log_traffic


logger = logging.getLogger(__name__)

SITE = "https://www.ubereats.com"
ROTATE_AFTER = 25
NAMED_ROWS = 12
# Parallel calls spread over several sticky IPs (Uber refuses an IP that bursts), a couple per IP at most.
ACTIVE_LINES = 4
PER_LINE_CONCURRENCY = 2
# Comparisons (dozens of upstream calls each) in flight at once; one more gets a JSON `busy` instead of queueing.
MAX_HEAVY = 3
HEDGE_MAX_INFLIGHT = 6
LIGHT_REST = 30.0

# sortAndFilters ids. The same in every market checked (US, GB, JP by omkarcloud; FR here).
_SORT = "1c7cf7ef-730f-431f-9072-26bc39f7c021"
_SORTS = {"recommended": "3c7cf7ef-730f-431f-9072-26bc39f7c022", "rating": "5991d63c-4d42-46bc-8301-ce224557e615",
          "eta": "5c7cf7ef-730f-431f-9072-26bc39f7c024"}
_RATING = "b19c8978-203c-4a89-a23e-e4842febe4ff"
_RATINGS = {3.0: "80635370-646d-11ee-9e1f-9dde45bcea83", 3.5: "334823d0-646e-11ee-a308-016b4994ba14",
            4.0: "2c7cf7ef-730f-431f-9072-26bc39f7c042", 4.5: "2c7cf7ef-730f-431f-9072-26bc39f7c043",
            5.0: "5ac23040-646e-11ee-b477-a9228312172d"}
_PRICE = "2c7cf7ef-730f-431f-9072-46bc39f7c021"
_PRICES = {1: "2c7cf7ef-730f-431f-9072-26bc39f7c032", 2: "2c7cf7ef-730f-431f-9072-26bc39f7c033",
           3: "2c7cf7ef-730f-431f-9072-26bc39f7c034", 4: "2c7cf7ef-730f-431f-9072-26bc39f7c035"}
_FEE = "2c7cf7ef-730f-431f-9072-27bc39f7c021"
_FEES = {0: "2c7cf7ef-730f-431f-9072-26bc39f7c022", 2: "2c7cf7ef-730f-431f-9072-26bc39f7c023", 3: "2c7cf7ef-730f-431f-9072-26bc39f7c024"}
_DEALS = ("33e0f7cc-8927-4dac-a92e-19a296aab097", "g996476c-2b1b-4db2-b40a-13d43cb117dc")
_TOP = ("f844706c-2b1b-4db2-b40a-13d43cb338da", "12ce1932-1878-4e2e-80d0-5760c095c641")
_VERTICALS = {"all": "ALL", "restaurants": "RESTAURANTS", "grocery": "SHOP", "alcohol": "ALCOHOL"}
_NOT_FOUND = ("invalid_uuid", "store not found", "not_found", "invalid store uuid", "item not found")


class UberEatsError(RuntimeError):
    def __init__(self, message: str, *, code: str = "upstream_error", status: int = 502, retry_after: int | None = None,
                 candidates: list | None = None):
        super().__init__(message)
        self.candidates = candidates
        self.code = code
        self.status = status
        self.retry_after = retry_after


FEES_NOTE = ("Uber Eats n'affiche pas les frais de livraison aux visiteurs sans compte : delivery_fee n'apparaît que sur les "
             "magasins qui l'annoncent (ex. livraison offerte). max_delivery_fee filtre les magasins dont les frais sont "
             "inférieurs ou égaux à 0, 2 ou 3 €.")


class _Blocked(Exception):
    """The exit IP was refused (403/429/HTML/reCAPTCHA)."""


class _Transient(Exception):
    """Network / proxy / 5xx failure: retried on another line."""


def _point_key(point: dict | None) -> tuple | None:
    if not point:
        return None
    return round(float(point["latitude"]), 4), round(float(point["longitude"]), 4)


def _km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lng1, lat2, lng2 = map(math.radians, (*a, *b))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lng2 - lng1) / 2) ** 2
    return round(6371.0 * 2 * math.asin(math.sqrt(h)), 2)


def _pick(item: dict[str, Any], fields: str | None) -> dict[str, Any]:
    """`fields=name,price,unit_price` keeps those (and the id) to shrink a long list."""
    if not fields:
        return item
    wanted = {f.strip() for f in fields.split(",") if f.strip()} | {"id"}
    return {k: v for k, v in item.items() if k in wanted}


def _public(item: dict[str, Any], *, description: bool = True, image: bool = False, fields: str | None = None) -> dict[str, Any]:
    out = {k: v for k, v in item.items() if not k.startswith("_")}
    if not description:
        out.pop("description", None)
    if not image:
        out.pop("image", None)
        out.pop("images", None)
    return _pick(out, fields)


class UberEatsClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.locale = settings.locale.lower()
        self._pool = ProxyPool(settings.proxy_lines(), min_gap=settings.proxy_line_gap, rest=settings.proxy_rest,
                               sticky_ttl=settings.proxy_sticky_ttl, max_wait=settings.proxy_max_wait)
        self._direct: AsyncSession | None = None
        self._sessions: dict[str, AsyncSession] = {}
        self._active: list[str] = []
        self._uses: dict[str, int] = {}
        self._inflight: dict[str, int] = {}
        self._heavy = 0
        self._line_lock = asyncio.Lock()
        self._proxy_until = 0.0
        self._dns: dict[str, tuple[float, str]] = {}
        self._slots = asyncio.Semaphore(settings.max_concurrency)
        self._cache: OrderedDict[tuple, tuple[float, Any]] = OrderedDict()
        self._stores: OrderedDict[str, tuple[float, dict]] = OrderedDict()
        self._pending: dict[tuple, asyncio.Task] = {}
        # Locations learnt from any answer, so later calls need no extra request.
        self._item_paths: OrderedDict[tuple[str, str], tuple[str, str]] = OrderedDict()
        self._store_points: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._aisle_modes: dict[str, bool] = {}
        self._mode_prior = True
        # TLS/browser fingerprints, rotated over sessions. Uber's bot defence flags a fingerprint (not an IP): on 2026-12-03
        # "chrome" got a reCAPTCHA on every call while firefox/safari passed, from fresh IPs and the server IP alike.
        self._profiles = [p.strip() for p in settings.impersonate.split(",") if p.strip()] or ["firefox133"]
        self._profile_rr = 0
        self._suspect: dict[str, float] = {}
        self._refusals: dict[str, list[float]] = {}
        self._store_types: OrderedDict[str, str] = OrderedDict()  # "grocery" | "restaurant", learnt from the products seen
        # Append-only store lists per (search, filters, address): pagination stays stable between calls.
        self._lists: OrderedDict[tuple, dict] = OrderedDict()
        self._store_names: OrderedDict[str, tuple[str | None, str | None]] = OrderedDict()
        self._item_info: OrderedDict[tuple[str, str], tuple[str | None, str | None]] = OrderedDict()
        self._traffic = {"requests": 0, "wire_bytes": 0, "uncompressed": 0, "cache_hits": 0, "line_switches": 0, "blocked": 0}
        self._last_success_at: str | None = None
        self._last_error: str | None = None

    # ---- lifecycle -------------------------------------------------------------------------

    async def start(self) -> None:
        if self.settings.warm_on_start and (self._pool or not self.settings.proxy_always):
            self._warm_task = asyncio.create_task(self._warm())

    async def _warm(self) -> None:
        try:
            await self._post("mapsSearchV1", {"query": "Paris"}, None, False, "address")
        except Exception:
            pass  # a failed warm-up only means the first real call connects itself

    async def close(self) -> None:
        warm = getattr(self, "_warm_task", None)
        if warm:
            warm.cancel()
        for task in list(self._pending.values()):
            task.cancel()
        sessions = list(self._sessions.values()) + ([self._direct] if self._direct else [])
        self._sessions.clear()
        self._direct = None
        for session in sessions:
            try:
                await session.close()
            except Exception:
                pass

    def health_status(self) -> dict[str, Any]:
        return {
            "status": "up",
            "locale": self.locale,
            "proxy_mode": "always" if self.settings.proxy_always else ("fallback" if self._pool else "direct"),
            "last_success_at": self._last_success_at,
            "last_error": self._last_error,
            "fingerprints": {p: ("avoided" if self._suspect.get(p, 0.0) > time.monotonic() else "ok") for p in self._profiles},
            "cached_stores": len(self._stores),
            "traffic": dict(self._traffic),
            "proxy_pool": self._pool.stats(),
        }

    # ---- transport -------------------------------------------------------------------------

    def _profile_for_new_session(self) -> str:
        now = time.monotonic()
        usable = [p for p in self._profiles if self._suspect.get(p, 0.0) <= now] or self._profiles
        self._profile_rr += 1
        return usable[self._profile_rr % len(usable)]

    def _new_session(self, proxy: str | None) -> AsyncSession:
        # discard_cookies: the site pins filters and dining mode to its cookies; each call sends its own.
        profile = self._profile_for_new_session()
        session = AsyncSession(impersonate=profile, proxy=proxy, max_clients=self.settings.max_concurrency,
                               discard_cookies=True, timeout=(self.settings.connect_timeout, self.settings.timeout))
        session._ue_profile = profile
        return session

    def _note_profile_refusal(self, profile: str | None) -> None:
        """Three refusals within two minutes: stop opening sessions with this fingerprint for ten minutes and let the
        live ones go (they are replaced by sessions with the other fingerprints)."""
        if not profile or len(self._profiles) < 2:
            return
        now = time.monotonic()
        recent = [t for t in self._refusals.get(profile, []) if now - t < 120] + [now]
        self._refusals[profile] = recent
        if len(recent) >= 3 and self._suspect.get(profile, 0.0) <= now:
            self._suspect[profile] = now + 600
            logger.warning("ubereats: fingerprint %s refused %d times in 2 min, avoided for 10 min", profile, len(recent))
            for line, session in list(self._sessions.items()):
                if getattr(session, "_ue_profile", None) == profile:
                    self._drop_session(line)
            if self._direct is not None and getattr(self._direct, "_ue_profile", None) == profile:
                self._direct = None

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
                infos = await asyncio.wait_for(asyncio.get_running_loop().getaddrinfo(
                    host, parts.port or 80, family=socket.AF_INET, type=socket.SOCK_STREAM), timeout=4)
                ip = infos[0][4][0]
                self._dns[host] = (time.monotonic() + self.settings.proxy_dns_ttl, ip)
            except Exception:
                if not cached:
                    return line
                ip = cached[1]  # stale beats a failing resolver
        netloc = parts.netloc.rsplit("@", 1)
        hostport = f"{ip}:{parts.port}" if parts.port else ip
        return urlunsplit(parts._replace(netloc=f"{netloc[0]}@{hostport}" if len(netloc) == 2 else hostport))

    def _use_proxy(self) -> bool:
        return self.settings.proxy_always or (bool(self._pool) and time.monotonic() < self._proxy_until)

    async def _pick(self, avoid: set | None = None) -> tuple[AsyncSession, str | None]:
        if not self._use_proxy():
            if self._direct is None:
                self._direct = self._new_session(None)
            return self._direct, None
        if not self._pool:
            raise UberEatsError("UBEREATS_PROXY_ALWAYS est actif mais aucun proxy n'est configuré.", code="no_proxy", status=503)
        async with self._line_lock:
            for line in list(self._active):
                if self._uses.get(line, 0) >= ROTATE_AFTER or self._pool.session_expired(line):
                    self._drop_session(line)
            usable = [l for l in self._active if l not in (avoid or ())]
            line = min(usable, key=lambda l: self._inflight.get(l, 0), default=None)
            if line is None or (self._inflight.get(line, 0) >= PER_LINE_CONCURRENCY and len(self._active) < ACTIVE_LINES):
                line, wait = self._pool.acquire()
                if wait > 0:
                    await asyncio.sleep(wait)
                # The pool hands out its idlest line, which may already be one of ours: never list a line twice (a
                # second copy outlived its counters and made every later call fail with a KeyError).
                if line not in self._active:
                    self._active.append(line)
                    self._uses[line] = 0
                    self._traffic["line_switches"] += 1
            self._uses[line] = self._uses.get(line, 0) + 1
            self._inflight[line] = self._inflight.get(line, 0) + 1
            session = self._sessions.get(line)
            if session is None:
                session = self._sessions[line] = self._new_session(await self._resolved(line))
        return session, line

    def _release(self, line: str | None) -> None:
        if line and self._inflight.get(line):
            self._inflight[line] -= 1

    def _drop_session(self, line: str | None) -> None:
        session = self._sessions.pop(line, None) if line else None
        self._active[:] = [l for l in self._active if l != line]
        self._uses.pop(line, None)
        if session is not None:
            loop = asyncio.get_running_loop()
            loop.call_later(30, lambda: loop.create_task(session.close()))

    def _refused(self, line: str | None, profile: str | None = None) -> None:
        self._traffic["blocked"] += 1
        self._note_profile_refusal(profile)
        if line is None:
            if self._pool:
                if time.monotonic() >= self._proxy_until:
                    logger.warning("ubereats: direct IP refused, proxy pool for %.0f s", self.settings.proxy_cooldown)
                self._proxy_until = time.monotonic() + self.settings.proxy_cooldown
            return
        self._pool.rest(line)
        self._drop_session(line)
        logger.warning("ubereats: %s refused, line rested (%s)", line_label(line), self._pool.stats())

    async def _post(self, name: str, body: dict, point: dict | None, pickup: bool, kind: str, *,
                    ctx: dict | None = None, avoid: set | None = None) -> Any:
        url = f"{SITE}/_p/api/{name}?localeCode={self.locale}"
        headers = {
            "accept": "*/*",
            "accept-language": self.settings.accept_language,
            "content-type": "application/json",
            "origin": SITE,
            "referer": f"{SITE}/{self.locale}/",
            "x-csrf-token": "x",
        }
        cookies = []
        if point:
            cookies.append("uev2.loc=" + quote(json.dumps({"latitude": point["latitude"], "longitude": point["longitude"]},
                                                          separators=(",", ":"))))
        if pickup:
            cookies.append("uev2.diningMode=PICKUP")
        if cookies:
            headers["cookie"] = "; ".join(cookies)
        payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()

        session, line = await self._pick(avoid or set())
        if ctx is not None:
            ctx["line"] = line
        started = time.monotonic()
        via = line_label(line)
        try:
            async with self._slots:
                response = await session.post(url, data=payload, headers=headers)
        except Exception as exc:  # curl / proxy / timeout
            log_traffic("ubereats", kind, "error", 0, via=via, ms=(time.monotonic() - started) * 1000)
            if line:
                self._pool.rest(line, LIGHT_REST)
                self._drop_session(line)
            raise _Transient(f"{type(exc).__name__}: {str(exc)[:120]}") from None
        finally:
            self._release(line)
        # Body (still compressed) + headers: what the proxy bills, minus the TLS/CONNECT overhead.
        wire = int(getattr(response, "response_size", 0) or getattr(response, "download_size", 0) or 0)
        raw = response.content or b""
        self._traffic["requests"] += 1
        self._traffic["wire_bytes"] += wire
        self._traffic["uncompressed"] += len(raw)
        log_traffic("ubereats", kind, response.status_code, wire, enc=response.headers.get("content-encoding"), via=via,
                    ms=(time.monotonic() - started) * 1000)
        status = response.status_code
        if status in (403, 429):
            self._refused(line, getattr(session, "_ue_profile", None))
            raise _Blocked(f"HTTP {status}")
        if not raw.lstrip().startswith(b"{"):
            if status >= 500:
                raise _Transient(f"HTTP {status}")
            self._refused(line, getattr(session, "_ue_profile", None))
            raise _Blocked("HTML au lieu de JSON")
        try:
            data = json.loads(raw)
        except ValueError:
            raise _Transient("JSON illisible") from None
        if not isinstance(data, dict):
            raise _Transient("réponse inattendue")
        if as_bot := P.as_dict(P.as_dict(data.get("metadata")).get("botdefense")):
            if as_bot.get("state"):
                self._refused(line, getattr(session, "_ue_profile", None))
                raise _Blocked("reCAPTCHA")
        if line:
            self._pool.ok(line)
        if data.get("status") != "success":
            failure = P.as_dict(data.get("data"))
            message, code = str(failure.get("message") or "").strip(), str(failure.get("code") or "")
            if status == 404 and b"ERR_MISSING_HANDLER" in raw:
                raise UberEatsError(f"L'appel {name} n'existe plus chez Uber Eats.", code="upstream_changed", status=502)
            if code == "404" or any(m in message.lower() for m in _NOT_FOUND):
                raise UberEatsError(message or "Introuvable.", code="not_found", status=404)
            if code in ("400", "422"):
                raise UberEatsError(f"Uber Eats a refusé la requête : {message or code}.", code="upstream_rejected", status=422)
            if status >= 500 or code.startswith("5"):
                raise _Transient(f"{name}: {message[:120] or code}")
            raise UberEatsError(f"Échec Uber Eats ({name}) : {message[:200] or code or 'inconnu'}.", code="upstream_error", status=502)
        return data.get("data")

    async def _hedged(self, name: str, body: dict, point: dict | None, pickup: bool, kind: str) -> Any:
        """One attempt; if it is still pending after `hedge_after` seconds (a slow proxy exit), the same call also starts
        on another IP and the first answer wins. Only while the service is not already busy."""
        wait = self.settings.hedge_after
        if not wait or not self._use_proxy():
            return await self._post(name, body, point, pickup, kind)
        first_ctx: dict = {}
        first = asyncio.create_task(self._post(name, body, point, pickup, kind, ctx=first_ctx))
        done, _ = await asyncio.wait({first}, timeout=wait)
        if done or sum(self._inflight.values()) > HEDGE_MAX_INFLIGHT:
            return await first
        self._traffic["hedged"] = self._traffic.get("hedged", 0) + 1
        second = asyncio.create_task(self._post(name, body, point, pickup, kind, avoid={first_ctx.get("line")}))
        pending, error = {first, second}, None
        try:
            while pending:
                done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    if task.exception() is None:
                        return task.result()
                    error = error or task.exception()
            raise error
        finally:
            for task in pending:
                task.cancel()
                task.add_done_callback(lambda t: t.cancelled() or t.exception())

    async def rpc(self, name: str, body: dict, *, point: dict | None = None, pickup: bool = False, kind: str = "other") -> Any:
        last = ""
        blocked = 0
        for _ in range(self.settings.max_attempts):
            try:
                return await self._hedged(name, body, point, pickup, kind)
            except _Blocked as exc:
                blocked += 1
                last = str(exc)
            except _Transient as exc:
                last = str(exc)
                logger.info("ubereats: %s retried after %s", name, last)
        self._last_error = f"{name}: {last}"
        if blocked == self.settings.max_attempts:
            raise UberEatsError("Uber Eats bloque les adresses IP utilisées (anti-robot). Réessayer plus tard.",
                                code="blocked", status=503, retry_after=60)
        raise UberEatsError(f"Uber Eats ne répond pas ({last}).", code="upstream_unavailable", status=502, retry_after=5)

    # ---- cache -------------------------------------------------------------------------------

    async def _cached(self, key: tuple, ttl: float, loader, *, kind: str, force: bool = False):
        use_cache = self.settings.cache_enabled and ttl > 0
        if use_cache and not force:
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                self._cache.move_to_end(key)
                self._traffic["cache_hits"] += 1
                log_traffic("ubereats", kind, "cache", 0)
                return hit[1]
        if key not in self._pending:
            if len(self._pending) >= self.settings.max_pending:
                raise UberEatsError("Trop de requêtes Uber Eats en cours.", code="busy", status=503, retry_after=2)

            async def load():
                try:
                    result = await loader()
                except UberEatsError as exc:
                    if exc.status >= 500:
                        self._last_error = exc.code
                    raise
                finally:
                    self._pending.pop(key, None)
                self._last_success_at = datetime.now(UTC).isoformat(timespec="seconds")
                if use_cache:
                    self._cache[key] = (time.monotonic() + ttl, result)
                    self._cache.move_to_end(key)
                    while len(self._cache) > self.settings.cache_max_entries:
                        self._cache.popitem(last=False)
                return result

            task = self._pending[key] = asyncio.create_task(load())
            task.add_done_callback(lambda done: None if done.cancelled() else done.exception())
        return await asyncio.shield(self._pending[key])

    async def guard(self, work):
        """Bound one API call (retries and fan-out included) by the configured deadline."""
        try:
            async with asyncio.timeout(self.settings.deadline):
                return await work
        except TimeoutError:
            self._last_error = "upstream_timeout"
            raise UberEatsError("Délai maximal dépassé en interrogeant Uber Eats.", code="upstream_timeout", status=504,
                                retry_after=5) from None

    # ---- memory of ids ---------------------------------------------------------------------

    def _remember_items(self, store_id: str, items) -> None:
        for item in items:
            if item.get("id") and item.get("_section") and item.get("_subsection"):
                key = (store_id, item["id"])
                self._item_paths[key] = (item["_section"], item["_subsection"])
                self._item_paths.move_to_end(key)
                if item.get("category") or item.get("kind"):
                    self._item_info[key] = (item.get("category"), item.get("kind"))
                    while len(self._item_info) > 50000:
                        self._item_info.popitem(last=False)
        while len(self._item_paths) > 50000:
            self._item_paths.popitem(last=False)

    def _remember_point(self, store_id: str | None, lat: float | None, lng: float | None) -> None:
        if store_id and lat is not None and lng is not None:
            self._store_points[store_id] = (lat, lng)
            self._store_points.move_to_end(store_id)
            while len(self._store_points) > 20000:
                self._store_points.popitem(last=False)

    # ---- addresses ---------------------------------------------------------------------------

    def _in_country(self, rows: list[dict]) -> list[dict]:
        """Only places of the configured market ("Rivoli Avenue, Spanish Town, Jamaïque" is not Paris)."""
        country = P.fold(self.settings.country_name)
        local = [r for r in rows if P.fold(r.get("addressLine2")).rstrip(" .").endswith(country)]
        return local or rows

    def _maps_query(self, text: str) -> str:
        return text if P.fold(self.settings.country_name) in P.fold(text) else f"{text}, {self.settings.country_name}"

    async def _places(self, text: str) -> list[dict]:
        async def load():
            return await self.rpc("mapsSearchV1", {"query": self._maps_query(text)}, kind="address") or []

        rows = await self._cached(("maps", P.fold(text).strip()), self.settings.address_ttl, load, kind="address")
        return self._in_country([r for r in rows if isinstance(r, dict) and r.get("id")])

    async def addresses(self, *, query: str, limit: int = 5) -> dict[str, Any]:
        rows = [r for r in await self._places(query) if P.is_address(r)]  # streets and towns, not businesses or schools
        candidates = [P.address_candidate(r) for r in rows][:limit]
        hint = None if candidates else ("Aucune rue ni commune trouvée pour ce texte : précise la commune ou le code postal "
                                        "(« 1 rue de la gare, 14100 Lisieux »), ou essaie le nom de la commune seul.")
        return {"query": query, "count": len(candidates), "hint": hint,
                "addresses": [{k: v for k, v in c.items() if k != "provider"} for c in candidates]}

    @staticmethod
    def _ambiguous(rows: list[dict], reason: str) -> UberEatsError:
        options = [{"name": r.get("addressLine1"), "address": r.get("addressLine2"), "place_id": r.get("id")} for r in rows[:6]]
        text = " | ".join(f"{o['name']}, {o['address']}" for o in options)
        return UberEatsError(f"Adresse ambiguë : {reason} Propositions : {text}. Redonne l'adresse avec la commune ou le code "
                             "postal, ou passe address=place:<place_id>.", code="address_ambiguous", status=422, candidates=options)

    async def resolve(self, address: str) -> tuple[dict, dict[str, Any]]:
        """Text address, 'lat,lng' or 'place:<place_id>' -> (delivery point, public location)."""
        try:
            latlng = refs.parse_latlng(address)
        except refs.RefError as exc:
            raise UberEatsError(str(exc), code="invalid_address", status=422) from None
        if latlng:
            point = {"latitude": latlng[0], "longitude": latlng[1]}
            return point, {"latitude": latlng[0], "longitude": latlng[1]}

        async def load():
            if address.lower().startswith("place:"):
                hit = {"id": address[6:].strip(), "provider": "google_places"}
            else:
                rows = await self._places(address)
                rows = [r for r in rows if P.is_address(r)] or rows
                hit = rows[0] if rows else None
                folded = P.fold(address)
                tail = [t for t in P.terms(address.rsplit(",", 1)[1]) if not t.isdigit()] if "," in address else []
                commune = lambda r: P.fold(r.get("addressLine1") if "geography" in {str(c).lower() for c in r.get("categories") or []}  # noqa: E731
                                           else (r.get("addressLine2") or "").split(",")[0]).strip()
                bare = " ".join(t for t in P.terms(re.sub(r"\b\d{5}\b", " ", address)) if not t.isdigit())
                towns = [r for r in rows if "geography" in {str(c).lower() for c in r.get("categories") or []}
                         and " ".join(P.terms(r.get("addressLine1"))) == bare]
                if len(towns) == 1:
                    hit = towns[0]  # the text is exactly a town's name: "Lisieux", "Rocques 14100"
                elif rows and tail:
                    # "Place X, Lisieux" must not resolve to a "Place X" in another town.
                    local = [r for r in rows if all(t in P.fold(f"{r.get('addressLine1')} {r.get('addressLine2')}") for t in tail)]
                    if not local:
                        raise self._ambiguous(rows, f"aucune proposition ne contient « {address.rsplit(',', 1)[1].strip()} ».")
                    hit = local[0]
                elif rows and re.search(r"\b\d{5}\b", address):
                    # "Rocques 14100": a lone place name must be the commune of a candidate, not just a street name.
                    words = [t for t in P.terms(re.sub(r"\b\d{5}\b", " ", address)) if not t.isdigit()]
                    if len(words) == 1 and not any(words[0] in commune(r) for r in rows):
                        raise self._ambiguous(rows, f"aucune proposition n'est dans la commune « {words[0]} ».")
                elif rows:
                    named = [r for r in rows if commune(r) and commune(r) in folded]
                    if named:
                        hit = named[0]
                    elif len({commune(r) for r in rows[:5]}) > 1:
                        raise self._ambiguous(rows, "plusieurs communes correspondent et aucune n'est indiquée.")
            if hit is None:
                raise UberEatsError(f"Adresse introuvable : « {address} ».", code="address_not_found", status=404)
            data = await self.rpc("getDeliveryLocationV1", {"placeId": hit["id"], "provider": hit.get("provider") or "google_places",
                                                            "source": "manual_auto_complete"}, kind="address")
            location = P.resolved_location(data or {})
            if location["latitude"] is None or location["longitude"] is None:
                raise UberEatsError(f"Adresse introuvable : « {address} ».", code="address_not_found", status=404)
            return location

        location = await self._cached(("address", P.fold(address).strip()), self.settings.address_ttl, load, kind="address")
        point = {"latitude": location["latitude"], "longitude": location["longitude"]}
        return point, {k: v for k, v in location.items() if k != "query" and v is not None}

    # ---- stores around an address -----------------------------------------------------------

    @staticmethod
    def _filters(sort: str, min_rating: float | None, price_levels: list[int] | None, offers: bool, top_rated: bool,
                 *, always_sort: bool, max_delivery_fee: float | None = None) -> list[dict]:
        out = []

        def add(uuid: str, *options: str) -> None:
            out.append({"uuid": uuid, "options": [{"uuid": o} for o in options]})

        if sort != "recommended" or always_sort:
            add(_SORT, _SORTS[sort])
        if min_rating is not None:
            add(_RATING, _RATINGS[float(min_rating)])
        if price_levels:
            add(_PRICE, *[_PRICES[p] for p in sorted(set(price_levels))])
        if max_delivery_fee is not None:
            add(_FEE, _FEES[int(max_delivery_fee)])
        if offers:
            add(*_DEALS)
        if top_rated:
            add(*_TOP)
        return out

    def _cards(self, feed: dict, origin: tuple[float, float] | None) -> list[dict[str, Any]]:
        cards = []
        for card in P.feed_cards(feed, self.locale):
            self._remember_point(card["id"], card.get("latitude"), card.get("longitude"))
            self._remember_name(card["id"], card.get("name"), card.get("url"))
            if card.get("distance_km") is None and origin and card.get("latitude") is not None:
                card["distance_km"] = _km(origin, (card["latitude"], card["longitude"]))
            cards.append(card)
        return cards

    def _remember_type(self, store_id: str | None, items: list[dict]) -> None:
        """Supermarket products carry a productInfo (product_id); a restaurant's dishes do not."""
        if store_id and items:
            self._store_types[store_id] = "grocery" if any(i.get("_product") for i in items) else "restaurant"
            self._store_types.move_to_end(store_id)
            while len(self._store_types) > 20000:
                self._store_types.popitem(last=False)

    def _remember_name(self, store_id: str | None, name: str | None, url: str | None) -> None:
        if store_id and (name or url):
            self._store_names[store_id] = (name, url)
            self._store_names.move_to_end(store_id)
            while len(self._store_names) > 20000:
                self._store_names.popitem(last=False)

    def _store_header(self, store_id: str) -> dict[str, Any]:
        bundle = self._stores.get(store_id, (0, None))[1]
        if bundle:
            return {"id": store_id, "name": bundle["details"]["name"], "url": bundle["details"]["url"]}
        name, url = self._store_names.get(store_id, (None, None))
        return {k: v for k, v in {"id": store_id, "name": name, "url": url}.items() if v}

    async def _listing(self, *, rpc_name: str, body_for, ident: str, point: dict, pickup: bool, kind: str, start: int,
                       limit: int, accept) -> dict:
        """Append-only list of store cards for one search: later pages extend it instead of re-asking Uber, whose
        ranking changes between calls (duplicates and holes). Cached `search_ttl`; fetched in chunks of >= 20 stores."""
        key = (rpc_name, ident, _point_key(point), pickup)
        now = time.monotonic()
        state = self._lists.get(key)
        if state is None or state["expires"] <= now or not self.settings.cache_enabled or not self.settings.search_ttl:
            state = {"cards": [], "seen": set(), "next": 0, "done": False, "matched": {}, "lock": asyncio.Lock(),
                     "expires": now + self.settings.search_ttl, "at": datetime.now(UTC).isoformat(timespec="seconds")}
            self._lists[key] = state
            while len(self._lists) > 64:
                self._lists.popitem(last=False)
        else:
            self._lists.move_to_end(key)
        origin = (point["latitude"], point["longitude"])

        def passing() -> int:
            return sum(1 for card in state["cards"][start:] if accept(card))

        async with state["lock"]:
            fetched = False
            for _ in range(5):
                have = passing()
                if state["done"] or have >= limit:
                    break
                size = min(80, max(limit - have + 4, 20))  # headers and carousels take page slots: ask a little more
                feed = await self.rpc(rpc_name, body_for(state["next"], size), point=point, pickup=pickup, kind=kind) or {}
                fetched = True
                for card in self._cards(feed, origin):
                    if card["id"] not in state["seen"]:
                        state["seen"].add(card["id"])
                        state["cards"].append(card)
                state["matched"].update(self._matched_items(feed))
                meta = P.as_dict(feed.get("meta"))
                following = to_offset(meta)
                if not (meta.get("hasMore") and P.as_list(feed.get("feedItems"))) or following is None or following <= state["next"]:
                    state["done"] = True
                else:
                    state["next"] = following
            if not fetched:
                self._traffic["cache_hits"] += 1
                log_traffic("ubereats", kind, "cache", 0)
            self._last_success_at = datetime.now(UTC).isoformat(timespec="seconds")
        return state

    @staticmethod
    def _slice(state: dict, start: int, limit: int, accept) -> tuple[list[dict], int | None]:
        out, index = [], start
        while index < len(state["cards"]) and len(out) < limit:
            card = state["cards"][index]
            index += 1
            if accept(card):
                out.append(card)
        return out, (index if index < len(state["cards"]) or not state["done"] else None)

    @staticmethod
    def _shape(card: dict, *, image: bool, coordinates: bool, fees: bool) -> dict[str, Any]:
        out = dict(card)
        for flag, keys in ((image, ("image",)), (coordinates, ("latitude", "longitude")), (fees, ("delivery_fee",))):
            if not flag:
                for key in keys:
                    out.pop(key, None)
        return out

    async def _grocery_ids(self, query: str, point: dict, pickup: bool) -> set[str] | None:
        """Ids of the supermarkets Uber lists for this search (its `courses` vertical; one cached ~15 KB call): the search
        cards carry no store type. None when the lookup failed (the type then stays unknown)."""
        try:
            # One page (pageSize=20 via _listing's minimum) is enough: never paginate multiple times just to tag types.
            state = await self._search_state(query, point, "grocery", "recommended", None, None, False, False, pickup, None,
                                             0, 1, lambda c: True)
        except UberEatsError:
            return None
        for store_id in state["seen"]:
            self._store_types[store_id] = "grocery"
        return set(state["seen"])

    def _type_of(self, store_id: str, shop: set[str] | None, vertical: str) -> str | None:
        if vertical == "grocery":
            return "grocery"
        known = self._store_types.get(store_id)
        if known:
            return known
        return "restaurant" if shop is not None and vertical in ("all", "restaurants") else None

    async def search(self, *, query: str, address: str, vertical: str = "all", sort: str = "recommended",
                     min_rating: float | None = None, price_levels: list[int] | None = None, offers: bool = False,
                     top_rated: bool = False, pickup: bool = False, open_only: bool = False, limit: int = 20,
                     offset: int = 0, include_items: bool = True, include_image: bool = False,
                     include_coordinates: bool = False, include_fees: bool = False, max_delivery_fee: float | None = None,
                     include_related: bool = False) -> dict[str, Any]:
        point, location = await self.resolve(address)
        accept = (lambda c: c["is_open"]) if open_only else (lambda c: True)
        state = await self._search_state(query, point, vertical, sort, min_rating, price_levels, offers,
                                         top_rated, pickup, max_delivery_fee, offset, limit, accept)
        cards, next_offset = self._slice(state, offset, limit, accept)
        needs_shop = vertical in ("all", "restaurants") and any(c["id"] not in self._store_types for c in cards)
        shop = await self._grocery_ids(query, point, pickup) if needs_shop else None
        stores = []
        for card in cards:
            shaped = self._shape(card, image=include_image, coordinates=include_coordinates, fees=include_fees)
            store_type = self._type_of(card["id"], shop, vertical)
            if store_type and card["id"] not in self._store_types:
                self._store_types[card["id"]] = store_type
                self._store_types.move_to_end(card["id"])
                while len(self._store_types) > 20000:
                    self._store_types.popitem(last=False)
            shaped["type"] = store_type
            shaped["name_match"] = P.name_matches(query, card.get("name"))
            items = state["matched"].get(card["id"]) if include_items else None
            if items:
                kept = [{**i, "match": P.match_level(query, i["name"], i.get("category"))} for i in items]
                kept = [i for i in kept if include_related or i["match"] != "related"]
                kept.sort(key=lambda i: P.MATCH_RANK[i["match"]])
                if kept:
                    shaped["items"] = [_public(i, description=False, image=include_image) for i in kept]
            stores.append(shaped)
        out = {"query": query, "location": location, "fetched_at": state["at"], "count": len(stores),
               "next_offset": next_offset, "stores": stores}
        if include_fees:
            out["fees_note"] = FEES_NOTE
        return out

    async def _search_state(self, query, point, vertical, sort, min_rating, price_levels, offers, top_rated, pickup,
                            max_delivery_fee, offset, limit, accept, *, search_text: str | None = None):
        filters = self._filters(sort, min_rating, price_levels, offers, top_rated, always_sort=False,
                                max_delivery_fee=max_delivery_fee)
        text = P.upstream_text(search_text or query)

        def body_for(page_offset: int, size: int) -> dict:
            return {"userQuery": text, "sortAndFilters": filters, "vertical": _VERTICALS[vertical],
                    "searchSource": "SEARCH_SUGGESTION", "displayType": "SEARCH_RESULTS", "searchType": "GLOBAL_SEARCH",
                    "keyName": "", "cacheKey": "", "recaptchaToken": "", "date": "", "startTime": 0, "endTime": 0,
                    "pageInfo": {"offset": page_offset, "pageSize": size}}

        ident = json.dumps([P.fold(text).strip(), filters, vertical], sort_keys=True)
        return await self._listing(rpc_name="getSearchFeedV1", body_for=body_for, ident=ident, point=point, pickup=pickup,
                                   kind="search", start=offset, limit=limit, accept=accept)

    def _matched_items(self, feed: dict) -> dict[str, list[dict[str, Any]]]:
        """Products the site matched inside each store (grocery/alcohol search: MINI_STORE_WITH_ITEMS)."""
        out: dict[str, list[dict[str, Any]]] = {}
        for row in P.as_list(P.as_dict(feed).get("feedItems")):
            mini = P.as_dict(P.as_dict(row).get("miniStoreWithItems"))
            store_id = P.text(P.as_dict(mini.get("store")).get("storeUuid"))
            if not store_id:
                continue
            catalog = {P.text(c.get("uuid")): c for c in P.as_list(P.as_dict(mini.get("standardItemsPayload")).get("catalogItems"))
                       if isinstance(c, dict)}
            items = []
            for shown in P.as_list(mini.get("items")):
                shown = P.as_dict(shown)
                item_id = P.text(shown.get("uuid"))
                if not item_id:
                    continue
                full = P.catalog_item(catalog.get(item_id) or {"uuid": item_id})
                full["name"] = full["name"] or P.text(shown.get("title"))
                if full["price"] is None:
                    full["price"] = next((P.to_float(P.text(s)) for s in P.as_list(shown.get("subtitles")) if P.to_float(P.text(s)) is not None), None)
                    per_unit = P.unit_price(full["name"], full["price"])
                    if per_unit:
                        full["unit_price"], full["unit"] = per_unit
                items.append(full)
            self._remember_items(store_id, items)
            self._remember_type(store_id, items)
            out[store_id] = items
        return out

    async def stores(self, *, address: str, sort: str = "recommended", min_rating: float | None = None,
                     price_levels: list[int] | None = None, offers: bool = False, top_rated: bool = False,
                     pickup: bool = False, open_only: bool = False, limit: int = 30, offset: int = 0,
                     include_image: bool = False, include_coordinates: bool = False, include_fees: bool = False,
                     max_delivery_fee: float | None = None) -> dict[str, Any]:
        point, location = await self.resolve(address)
        # An explicit sort turns the 450 KB home feed (carousels) into a plain ~33 KB store list.
        filters = self._filters(sort, min_rating, price_levels, offers, top_rated, always_sort=True,
                                max_delivery_fee=max_delivery_fee)

        def body_for(page_offset: int, size: int) -> dict:
            return {"userQuery": "", "sortAndFilters": filters, "pageInfo": {"offset": page_offset, "pageSize": size}}

        accept = (lambda c: c["is_open"]) if open_only else (lambda c: True)
        state = await self._listing(rpc_name="getFeedV1", body_for=body_for, ident=json.dumps(filters, sort_keys=True),
                                    point=point, pickup=pickup, kind="feed", start=offset, limit=limit, accept=accept)
        cards, next_offset = self._slice(state, offset, limit, accept)
        note = None
        if not cards and not offset and not (min_rating or price_levels or offers or top_rated or open_only or max_delivery_fee is not None):
            note = "Aucun magasin ne livre cette adresse sur Uber Eats (zone non couverte) : vérifier l'adresse avec /address."
        out = {"location": location, "fetched_at": state["at"], "count": len(cards), "next_offset": next_offset,
               "stores": [self._shape(c, image=include_image, coordinates=include_coordinates, fees=include_fees) for c in cards],
               "note": note}
        if include_fees:
            out["fees_note"] = FEES_NOTE
        return out

    async def categories(self, *, address: str) -> dict[str, Any]:
        point, location = await self.resolve(address)

        async def load():
            return P.popular(await self.rpc("getSearchHomeV2", {"dropPastOrders": True}, point=point, kind="home") or {})

        data = await self._cached(("home", _point_key(point)), self.settings.categories_ttl, load, kind="home")
        return {"location": location, **data}

    async def suggestions(self, *, query: str, address: str) -> dict[str, Any]:
        point, location = await self.resolve(address)

        async def load():
            rows = await self.rpc("getSearchSuggestionsV1", {"userQuery": query, "date": "", "startTime": 0, "endTime": 0,
                                                             "vertical": "ALL"}, point=point, kind="suggest") or []
            found = P.suggestions(rows, self.locale)
            for row in found:
                if row["type"] == "store":
                    self._remember_name(row.get("store_id"), row.get("text"), row.get("url"))
            return found

        rows = await self._cached(("suggest", P.fold(query), _point_key(point)), self.settings.suggest_ttl, load, kind="suggest")
        return {"query": query, "count": len(rows), "suggestions": rows}

    # ---- one store ---------------------------------------------------------------------------

    @staticmethod
    def _store_id(value: str) -> str:
        try:
            return refs.parse_store(value)
        except refs.RefError as exc:
            raise UberEatsError(str(exc), code="invalid_store", status=422) from None

    async def _bundle(self, store_id: str, *, force: bool = False) -> dict[str, Any]:
        now = time.monotonic()
        hit = self._stores.get(store_id)
        if hit and hit[0] > now and not force and self.settings.cache_enabled:
            self._stores.move_to_end(store_id)
            self._traffic["cache_hits"] += 1
            log_traffic("ubereats", "store", "cache", 0)
            return hit[1]

        async def load():
            body = {"storeUuid": store_id, "diningMode": "DELIVERY", "time": {"asap": True}, "cbType": "EATER_ENDORSED"}
            try:
                data = await self.rpc("getStoreV1", body, kind="store")
            except UberEatsError as exc:
                if exc.code in ("not_found", "upstream_rejected"):
                    raise UberEatsError("Magasin introuvable sur Uber Eats.", code="store_not_found", status=404) from None
                raise
            if not isinstance(data, dict) or not data.get("uuid"):
                raise UberEatsError("Magasin introuvable sur Uber Eats.", code="store_not_found", status=404)
            bundle = P.store_bundle(data, self.locale)
            bundle["at"] = datetime.now(UTC).isoformat(timespec="seconds")
            self._remember_name(store_id, bundle["details"]["name"], bundle["details"]["url"])
            self._remember_items(store_id, bundle["items"].values())
            self._store_types[store_id] = "grocery" if bundle["is_grocery"] else "restaurant"
            self._store_types.move_to_end(store_id)
            while len(self._store_types) > 20000:
                self._store_types.popitem(last=False)
            details = bundle["details"]
            self._remember_point(store_id, details.get("latitude"), details.get("longitude"))
            if self.settings.cache_enabled and self.settings.store_ttl:
                self._stores[store_id] = (time.monotonic() + self.settings.store_ttl, bundle)
                self._stores.move_to_end(store_id)
                while len(self._stores) > self.settings.store_cache_max_entries:
                    self._stores.popitem(last=False)
            return bundle

        # Uncached in the generic cache (the store LRU holds it); _cached still merges simultaneous loads.
        return await self._cached(("store", store_id, now if force else 0), 0, load, kind="store")

    async def store(self, *, store: str, address: str | None = None, include_hours: bool = True,
                    include_image: bool = False, fresh: bool = False, include_fees: bool = False,
                    open_at: str | None = None) -> dict[str, Any]:
        store_id = self._store_id(store)
        # Address lookup and store load do not depend on each other.
        located, bundle = await asyncio.gather(self.resolve(address) if address else self._none(), self._bundle(store_id, force=fresh))
        details = dict(bundle["details"])
        if located and details.get("latitude") is not None:
            origin = (located[0]["latitude"], located[0]["longitude"])
            details["distance_km"] = _km(origin, (details["latitude"], details["longitude"]))
        check = self._open_check(details.get("hours"), open_at) if open_at else None
        if not include_hours:
            details.pop("hours", None)
        if not include_image:
            details.pop("image", None)
        fees = details.pop("fees", None)
        if include_fees:
            details.update(fees or {})
            details["fees_note"] = FEES_NOTE
        categories = [{k: v for k, v in c.items() if not k.startswith("_")} for c in bundle["categories"]]
        out = {**details, "timezone": "Europe/Paris", "fetched_at": bundle.get("at"), "item_count": len(bundle["items"])}
        if check:
            out["open_at_check"] = check
        if bundle["is_grocery"]:
            out["aisles"] = bundle["aisles"]
            out["storefront"] = categories
            out["catalog_note"] = ("Supermarché : seuls les rayons mis en avant sont chargés ici. Utiliser /store/items "
                                   "avec category=<rayon> pour parcourir un rayon, ou query pour chercher un produit.")
        else:
            out["categories"] = categories
        return out

    @staticmethod
    def _open_check(hours: list[dict] | None, when: str) -> dict[str, Any]:
        """`open_at` = "23:00" (today) or "samedi 23:00", in Paris time, against the store's weekly hours."""
        from datetime import datetime as dt
        from zoneinfo import ZoneInfo
        match = re.fullmatch(r"\s*(?:([A-Za-zéèû]+)\s+)?(\d{1,2})\s*[:hH]\s*(\d{2})?\s*", when or "")
        if not match or int(match.group(2)) > 23 or int(match.group(3) or 0) > 59:
            raise UberEatsError("open_at : « 23:00 », « 23h », « 23h30 » ou « samedi 23h ».", code="invalid_parameter", status=422)
        now = dt.now(ZoneInfo("Europe/Paris"))
        weekday = P.day_index(match.group(1)) if match.group(1) else now.weekday()
        if weekday is None:
            raise UberEatsError("open_at : jour inconnu.", code="invalid_parameter", status=422)
        minute = int(match.group(3) or 0)
        minutes = int(match.group(2)) * 60 + minute
        return {"day": P._DAYS[weekday], "time": f"{int(match.group(2)):02d}:{minute:02d}",
                "is_open": P.open_at(hours, weekday, minutes)}

    @staticmethod
    async def _none():
        return None

    def _find_category(self, rows: list[dict], wanted: str) -> dict | None:
        wanted_fold = P.fold(wanted).strip()
        for row in rows:
            if row.get("id") and row["id"].lower() == wanted_fold:
                return row
        exact = [r for r in rows if P.fold(r.get("name")).strip() == wanted_fold]
        if exact:
            return exact[0]
        partial = [r for r in rows if wanted_fold and wanted_fold in P.fold(r.get("name"))]
        if partial:
            return partial[0]
        # Word prefixes, plural-tolerant: "boisson" -> "Boissons 🥤", "menu enfant" -> "Menus Enfant 🎈".
        wanted_terms = [t.rstrip("s") for t in P.terms(wanted)]
        for row in rows:
            name_terms = [t.rstrip("s") for t in P.terms(row.get("name"))]
            if wanted_terms and all(any(n.startswith(t) for n in name_terms) for t in wanted_terms):
                return row
        return None

    @staticmethod
    def _names(rows: list[dict]) -> str:
        names = [r["name"] for r in rows if r.get("name")]
        return " | ".join(names[:50]) + (" | …" if len(names) > 50 else "")

    @classmethod
    def _unknown(cls, label: str, wanted: str, rows: list[dict]) -> UberEatsError:
        return UberEatsError(f"{label} introuvable : « {wanted} ». Valeurs possibles : {cls._names(rows)}.",
                             code="category_not_found", status=404,
                             candidates=[{"id": r.get("id"), "name": r.get("name")} for r in rows if r.get("name")][:80])

    async def _instore(self, store_id: str, query: str, point: dict | None, *, grocery: bool) -> list[dict[str, Any]]:
        async def load():
            body = {"diningMode": "DELIVERY", "sectionUUIDs": None, "storeUUIDs": [store_id], "userQuery": P.upstream_text(query),
                    "isGrocery": grocery, "entrypointContext": "IN_STORE_SEARCH"}
            data = await self.rpc("getInStoreSearchV1", body, point=point, kind="instore") or {}
            items, seen = [], set()
            for sections in P.as_dict(data.get("catalogSectionsMap")).values():
                for group in P.catalog_groups(sections):
                    for item in group["items"]:
                        if item["id"] not in seen:
                            seen.add(item["id"])
                            items.append(item)
            self._remember_type(store_id, items)
            self._remember_items(store_id, items)
            return items

        return await self._cached(("instore", store_id, P.fold(query).strip()), self.settings.catalog_ttl, load, kind="instore")

    async def _section_info(self, store_id: str, section_id: str, point: dict | None = None) -> dict[str, Any]:
        """Aisle name and sub-aisle names of a catalogue section (one ~16 KB page, cached): the search answer only
        carries ids."""
        async def load():
            known = self._aisle_modes.get(store_id, self._mode_prior)  # the form that worked last time, by default
            where = point or await self._store_point(store_id)  # the delivery point is enough: no store load
            for collection in ([known, not known]):
                filters = {"storeUuid": store_id, "sectionUuids": [section_id], "subsectionUuids": None,
                           "shouldReturnSegmentedControlData": True}
                if collection:
                    filters["sectionTypes"] = ["COLLECTION"]
                data = await self.rpc("getCatalogPresentationV2", {"storeFilters": filters, "pagingInfo": {"enabled": True, "offset": 0},
                                                                   "sortAndFilters": None, "source": "NV_L2_CATALOG"},
                                      point=where, kind="catalog") or {}
                title, subs = P.breadcrumb_title(data), {x["id"]: x["name"] for x in P.subcategories(data)}
                if title or subs:
                    self._aisle_modes[store_id] = self._mode_prior = collection
                    return {"name": title, "subs": subs}
            return {"name": None, "subs": {}}

        return await self._cached(("section", store_id, section_id), self.settings.catalog_ttl, load, kind="catalog")

    async def _name_sections(self, store_id: str, items: list[dict], cap: int, point: dict | None = None, *,
                             need_subcategory: bool = True) -> None:
        """Give the returned supermarket products their `category` (aisle) and `subcategory`. Only the `cap` most
        frequent sections of the returned items are resolved (one request each, then cached): the rest stay unnamed."""
        if self._store_types.get(store_id) != "grocery":
            return
        wanted = [i for i in items if not i.get("category") and i.get("_section")]
        if not wanted:
            return
        # If only `category` is requested (not `subcategory`), reuse aisle names already in the cached store bundle.
        if not need_subcategory:
            bundle = self._stores.get(store_id, (0, None))[1]
            if bundle and bundle.get("aisles"):
                aisle_names = {a["id"]: a["name"] for a in bundle["aisles"] if a.get("id") and a.get("name")}
                remaining = []
                for item in wanted:
                    if item["_section"] in aisle_names:
                        item["category"] = aisle_names[item["_section"]]
                    else:
                        remaining.append(item)
                wanted = remaining
                if not wanted:
                    return
        counts: dict[str, int] = {}
        for item in wanted:
            counts[item["_section"]] = counts.get(item["_section"], 0) + 1
        top = sorted(counts, key=counts.get, reverse=True)[:cap]
        infos = []
        if top and store_id not in self._aisle_modes and len(top) > 1:
            # The right request form (with or without sectionTypes) differs per store: learn it on one section first,
            # the others then take the right form at once instead of each paying for the wrong one.
            infos.append((await asyncio.gather(self._section_info(store_id, top[0], point), return_exceptions=True))[0])
            top_rest = top[1:]
        else:
            top_rest = top
        infos += await asyncio.gather(*(self._section_info(store_id, sec, point) for sec in top_rest), return_exceptions=True)
        for sec, info in zip(top, infos):
            if isinstance(info, BaseException):
                continue  # the products are still returned, just without their aisle
            for item in wanted:
                if item["_section"] == sec:
                    item["category"] = info["name"]
                    item["subcategory"] = info["subs"].get(item.get("_subsection"))

    async def _store_point(self, store_id: str) -> dict:
        known = self._store_points.get(store_id)
        if known is None:
            details = (await self._bundle(store_id))["details"]
            known = (details["latitude"], details["longitude"])
        return {"latitude": known[0], "longitude": known[1]}

    async def _aisle(self, store_id: str, aisle_id: str, subcategory_id: str | None, wanted: int) -> tuple[list[dict], list[dict], bool]:
        """Walk a grocery aisle's pages (cached) until `wanted` products or the end; (items, sub-aisles, has_more)."""
        items: list[dict] = []
        seen: set[str] = set()
        subs: list[dict] = []
        upstream_offset: int | None = 0
        for _ in range(6):
            async def load(upstream_offset=upstream_offset):
                # Depending on the store, an aisle answers only with sectionTypes=COLLECTION or only without it;
                # the wrong guess is a ~0.6 KB empty state, and the right one is remembered per store.
                known = self._aisle_modes.get(store_id)
                modes = [known] if known is not None else [True, False]
                if known is not None:
                    modes.append(not known)
                page = None
                for collection in modes:
                    filters = {"storeUuid": store_id, "sectionUuids": [aisle_id],
                               "subsectionUuids": [subcategory_id] if subcategory_id else None,
                               "shouldReturnSegmentedControlData": True}
                    if collection:
                        filters["sectionTypes"] = ["COLLECTION"]
                    body = {"storeFilters": filters, "pagingInfo": {"enabled": True, "offset": upstream_offset},
                            "sortAndFilters": None, "source": "NV_L2_CATALOG"}
                    data = await self.rpc("getCatalogPresentationV2", body, point=await self._store_point(store_id),
                                          kind="catalog") or {}
                    page = {"groups": P.catalog_groups(data.get("catalog")), "subs": P.subcategories(data),
                            "paging": P.as_dict(data.get("pagingInfo"))}
                    if page["groups"] or upstream_offset:
                        self._aisle_modes[store_id] = self._mode_prior = collection
                        # Share section/sub-aisle names learned on page 0 so _section_info never re-fetches this aisle.
                        if not upstream_offset and not subcategory_id and self.settings.cache_enabled and self.settings.catalog_ttl:
                            title = P.breadcrumb_title(data)
                            if not title:
                                cached_bundle = self._stores.get(store_id, (0, None))[1]
                                if cached_bundle:
                                    title = next((a["name"] for a in cached_bundle.get("aisles") or [] if a.get("id") == aisle_id), None)
                            subs_map = {x["id"]: x["name"] for x in page["subs"] if x.get("id")}
                            if title or subs_map:
                                sec_key = ("section", store_id, aisle_id)
                                self._cache[sec_key] = (time.monotonic() + self.settings.catalog_ttl, {"name": title, "subs": subs_map})
                                self._cache.move_to_end(sec_key)
                                while len(self._cache) > self.settings.cache_max_entries:
                                    self._cache.popitem(last=False)
                        break
                return page

            page = await self._cached(("aisle", store_id, aisle_id, subcategory_id, upstream_offset), self.settings.catalog_ttl,
                                      load, kind="catalog")
            subs = subs or page["subs"]
            # Sub-aisle shelves come first and repeat products of the aisle's own list: the first sighting wins,
            # so a product keeps its precise sub-aisle as category.
            for group in page["groups"]:
                for item in group["items"]:
                    if item["id"] not in seen:
                        seen.add(item["id"])
                        items.append(item)
            self._remember_items(store_id, items)
            paging = page["paging"]
            more = bool(paging.get("hasMore")) and bool(page["groups"])
            if not more:
                return items, subs, False
            if len(items) >= wanted:
                return items, subs, True
            upstream_offset = P.to_int(paging.get("offset"))
            if upstream_offset is None:
                return items, subs, False
        return items, subs, True

    @staticmethod
    def _fields_hint(fields: str | None, extra: tuple[str, ...] = ()) -> list[str]:
        if not fields:
            return []
        valid = set(ItemSummary.model_fields) | set(extra)
        unknown = [f.strip() for f in fields.split(",") if f.strip() and f.strip() not in valid and f.strip() != "id"]
        return [f"Champs inconnus ignorés : {', '.join(unknown)}. Champs valides : {', '.join(sorted(valid))}."] if unknown else []

    def _mark_kinds(self, store_id: str, items: list[dict]) -> list[dict]:
        """A dish found by an in-store search that shares name and price with a known menu is that menu."""
        bundle = self._stores.get(store_id, (0, None))[1]
        keys = bundle["menu_keys"] if bundle else set()
        return [{**i, "kind": "menu"} if (P.fold(i.get("name")), i.get("price")) in keys else i for i in items]

    def _annotate(self, items: list[dict], query: str | None, include_related: bool) -> list[dict]:
        """Add `match` (exact / partial / related) for a text search and drop what Uber returned for other reasons."""
        if not query:
            return items
        out = [{**i, "match": P.match_level(query, i["name"], i.get("category"))} for i in items]
        return out if include_related else [i for i in out if i["match"] != "related"]

    async def store_items(self, *, store: str, category: str | None = None, subcategory: str | None = None,
                          query: str | None = None, address: str | None = None, price_min: float | None = None,
                          price_max: float | None = None, available_only: bool = False, offers_only: bool = False,
                          sort: str = "menu", limit: int = 30, offset: int = 0, include_description: bool = True,
                          include_image: bool = False, include_related: bool = False, unit: str | None = None,
                          fields: str | None = None) -> dict[str, Any]:
        store_id = self._store_id(store)
        out: dict[str, Any] = {}
        has_more_upstream = False
        point = None

        if query:
            # Skip the heavy 50-90 KB getStoreV1 call when the store is already known to be a supermarket
            # (supermarkets have no restaurant menus to tag) and we already have a delivery point.
            cached_bundle = self._stores.get(store_id)
            bundle = cached_bundle[1] if cached_bundle and cached_bundle[0] > time.monotonic() and self.settings.cache_enabled else None
            known_grocery = self._store_types.get(store_id) == "grocery"
            if known_grocery and (address or store_id in self._store_points):
                if address:
                    point, _ = await self.resolve(address)
                else:
                    known_pt = self._store_points[store_id]
                    point = {"latitude": known_pt[0], "longitude": known_pt[1]}
                items = await self._instore(store_id, query, point, grocery=True)
            else:
                # The store answer (cached 30 min) tells which dishes are menus; it loads while the address resolves.
                if address:
                    (point, _), bundle = await asyncio.gather(self.resolve(address), self._bundle(store_id))
                else:
                    bundle = await self._bundle(store_id)
                    point = await self._store_point(store_id)
                items = await self._instore(store_id, query, point, grocery=bool(bundle and bundle["is_grocery"]))
            items = self._annotate(self._mark_kinds(store_id, items), query, include_related)
            out["query"] = query
        else:
            bundle = await self._bundle(store_id)
            shelf = self._find_category(bundle["categories"], category) if category and bundle["is_grocery"] else None
            aisle_row = self._find_category(bundle["aisles"], category) if category and bundle["is_grocery"] else None
            if shelf is not None and aisle_row is None:
                # A storefront shelf (no aisle behind it): its products are already in the loaded store.
                items = [{**bundle["items"][i], "category": shelf["name"]} for i in shelf["_items"] if i in bundle["items"]]
                out["category"] = {"id": shelf["id"], "name": shelf["name"]}
            elif category and bundle["is_grocery"]:
                aisle = aisle_row
                if aisle is None:
                    raise self._unknown("Rayon", category, bundle["aisles"] + [{"id": c["id"], "name": c["name"]} for c in bundle["categories"]])
                sub_id = None
                if subcategory:
                    _, subs, _ = await self._aisle(store_id, aisle["id"], None, 1)
                    sub = self._find_category(subs, subcategory)
                    if sub is None:
                        raise self._unknown("Sous-rayon", subcategory, subs)
                    sub_id = sub["id"]
                    out["subcategory"] = sub
                items, subs, has_more_upstream = await self._aisle(store_id, aisle["id"], sub_id, offset + limit)
                out["category"] = {"id": aisle["id"], "name": aisle["name"]}
                if subs and not sub_id:
                    out["subcategories"] = subs
            elif category:
                found = self._find_category(bundle["categories"], category)
                if found is None:
                    raise self._unknown("Catégorie", category, bundle["categories"])
                items = [{**bundle["items"][i], "category": found["name"]} for i in found["_items"] if i in bundle["items"]]
                out["category"] = {"id": found["id"], "name": found["name"]}
            else:
                items = list(bundle["items"].values())

        if price_min is not None:
            items = [i for i in items if i.get("price") is not None and i["price"] >= price_min]
        if price_max is not None:
            items = [i for i in items if i.get("price") is not None and i["price"] <= price_max]
        if available_only:
            items = [i for i in items if not i.get("sold_out")]
        if offers_only:
            items = [i for i in items if i.get("promotion")]
        if unit:
            items = [i for i in items if i.get("unit") == unit]
        items = [dict(i) for i in items]
        P.flag_suspect_unit_prices(items)
        items = rank(items, sort)
        total = len(items)
        page = items[offset:offset + limit]
        wanted_fields = {f.strip() for f in fields.split(",")} if fields else None
        wants_aisle = wanted_fields is None or bool({"category", "subcategory"} & wanted_fields)
        if wants_aisle:
            need_sub = wanted_fields is None or "subcategory" in wanted_fields
            await self._name_sections(store_id, page, cap=6, point=point if query else None, need_subcategory=need_sub)
        more = offset + limit < total or has_more_upstream
        hints = []
        if not page and query:
            hints.append("Aucun article ne correspond dans ce magasin : essaie un mot plus court, ou include_related=true "
                         "pour voir ce qu'Uber Eats renvoie malgré tout.")
        hints += self._fields_hint(fields)
        hint = " ".join(hints) or None
        return {"store": self._store_header(store_id), **out, "hint": hint, "fetched_at": bundle.get("at") if bundle else None,
                "total": total if not has_more_upstream else None, "count": len(page),
                "next_offset": offset + len(page) if more and page else None,
                "items": [_public(i, description=include_description, image=include_image, fields=fields) for i in page]}

    async def item(self, *, item: str, store: str | None = None, include_image: bool = False) -> dict[str, Any]:
        try:
            ref = refs.parse_item(item)
        except refs.RefError as exc:
            raise UberEatsError(str(exc), code="invalid_item", status=422) from None
        store_id = ref["store"] or (self._store_id(store) if store else None)
        if not store_id:
            raise UberEatsError("`store` est requis quand `item` est un id et non un lien.", code="invalid_item", status=422)
        if ref["store"] and store and self._store_id(store) != ref["store"]:
            raise UberEatsError("Le magasin ne correspond pas à celui du lien de l'article.", code="invalid_item", status=422)
        item_id = ref["item"]
        path = (ref["section"], ref["subsection"]) if ref["section"] else self._item_paths.get((store_id, item_id))
        if path is None:
            await self._bundle(store_id)
            path = self._item_paths.get((store_id, item_id))
        if path is None:
            raise UberEatsError("Article absent de la carte chargée. Pour un produit de supermarché, passer par "
                                "/store/items (rayon ou recherche) avant /store/item.", code="item_not_found", status=404)

        async def load():
            body = {"itemRequestType": "ITEM", "storeUuid": store_id, "sectionUuid": path[0], "subsectionUuid": path[1],
                    "menuItemUuid": item_id, "cbType": "EATER_ENDORSED", "contextReferences": []}
            try:
                data = await self.rpc("getMenuItemV1", body, point=await self._store_point(store_id), kind="item")
            except UberEatsError as exc:
                if exc.code in ("not_found", "upstream_rejected"):
                    raise UberEatsError("Article introuvable.", code="item_not_found", status=404) from None
                raise
            if not isinstance(data, dict) or not data.get("uuid"):
                raise UberEatsError("Article introuvable.", code="item_not_found", status=404)
            return P.item_details(data)

        details = await self._cached(("item", store_id, item_id), self.settings.item_ttl, load, kind="item")
        header = self._store_header(store_id)
        public = _public(details, image=include_image)
        category, kind = self._item_info.get((store_id, item_id), (None, None))
        public["category"] = public.get("category") or category  # the item answer itself does not name its menu section
        public["kind"] = public.get("kind") or kind
        public["url"] = refs.item_link(header.get("url") or refs.store_link(store_id, None, self.locale), path[0], path[1], item_id)
        return {"store": header, "item": public}

    # ---- dish / product across stores ---------------------------------------------------------

    async def search_items(self, **kwargs: Any) -> dict[str, Any]:
        if self._heavy >= MAX_HEAVY:
            raise UberEatsError("Trop de comparaisons en cours : chacune interroge Uber Eats une vingtaine de fois. "
                                "Réessayer dans quelques secondes.", code="busy", status=503, retry_after=10)
        self._heavy += 1
        try:
            return await self._search_items(**kwargs)
        finally:
            self._heavy -= 1

    async def _search_items(self, *, query: str, address: str, vertical: str = "all", stores: int = 10, per_store: int = 3,
                           sort: str = "relevance", open_only: bool = True, pickup: bool = False,
                           price_min: float | None = None, price_max: float | None = None, offers_only: bool = False,
                           include_image: bool = False, store_query: str | None = None, store_ids: list[str] | None = None,
                           include_related: bool = False, unit: str | None = None, fields: str | None = None,
                           exclude_grocery: bool = False) -> dict[str, Any]:
        """Price of a dish/product in the stores `store_ids`, else those a search for `store_query` (a chain name) finds,
        else those the dish search itself finds. Every store is searched in full (its own catalogue search), not just
        the 3-5 products Uber shows in its search results."""
        point, location = await self.resolve(address)
        origin = (point["latitude"], point["longitude"])
        matched: dict[str, list] = {}
        shop_ids: set[str] | None = None
        if store_ids:
            cards = []
            for raw in store_ids[:20]:
                sid = self._store_id(raw)
                card = {"id": sid, **{k: v for k, v in self._store_header(sid).items() if k != "id"}}
                if sid in self._store_points:
                    card["distance_km"] = _km(origin, self._store_points[sid])
                cards.append(card)
        else:
            shop = None
            if exclude_grocery and vertical in ("all", "restaurants"):
                shop = await self._grocery_ids(query if not store_query else store_query, point, pickup)

            def accept(card):
                return (card["is_open"] or not open_only) and not (exclude_grocery and self._store_types.get(card["id"]) == "grocery")

            state = await self._search_state(store_query or query, point, vertical, "recommended", None, None, False, False,
                                             pickup, None, 0, stores, accept)
            cards, _ = self._slice(state, 0, stores, accept)
            matched = state["matched"]
            shop_ids = shop
        results = await asyncio.gather(*(self._items_of(card, query, matched, point, vertical) for card in cards),
                                       return_exceptions=True)
        # Only fall back to _grocery_ids if some returned store still has an unknown type after in-store searches.
        if not store_ids and shop_ids is None and vertical in ("all", "restaurants"):
            if any(c["id"] not in self._store_types for c in cards):
                shop_ids = await self._grocery_ids(query if not store_query else store_query, point, pickup)
        rows, failures, with_match, partial = [], 0, 0, 0
        for card, found in zip(cards, results):
            if isinstance(found, BaseException):
                failures += 1
                continue
            found, complete = found
            partial += 0 if complete else 1
            if exclude_grocery and self._store_types.get(card["id"]) == "grocery":
                continue
            ranked = self._annotate(self._mark_kinds(card["id"], found), query, include_related)
            if unit:
                ranked = [i for i in ranked if i.get("unit") == unit]
            if price_min is not None:
                ranked = [i for i in ranked if i.get("price") is not None and i["price"] >= price_min]
            if price_max is not None:
                ranked = [i for i in ranked if i.get("price") is not None and i["price"] <= price_max]
            if offers_only:
                ranked = [i for i in ranked if i.get("promotion")]
            if not ranked:
                continue
            with_match += 1
            store_ref = {k: card.get(k) for k in ("id", "name", "url", "rating", "eta_min", "eta_max", "distance_km", "is_open")}
            store_ref["type"] = self._type_of(card["id"], shop_ids, vertical)
            for item in rank(ranked, sort)[:per_store]:
                rows.append({**item, "store": {k: v for k, v in store_ref.items() if v is not None}})
        P.flag_suspect_unit_prices(rows)
        rows = rank(rows, sort)
        # Aisle names cost one request per section: only for the first rows, the ones an answer will show.
        head: dict[str, list[dict]] = {}
        for row in rows[:NAMED_ROWS]:
            head.setdefault(row["store"]["id"], []).append(row)
        wanted_fields = {f.strip() for f in fields.split(",")} if fields else None
        wants_aisle = wanted_fields is None or bool({"category", "subcategory"} & wanted_fields)
        if wants_aisle:
            need_sub = wanted_fields is None or "subcategory" in wanted_fields
            await asyncio.gather(*(self._name_sections(sid, group, cap=1, point=point, need_subcategory=need_sub) for sid, group in head.items()))
        rows = [{**_public(r, description=False, image=include_image, fields=fields), "store": r["store"]} for r in rows]
        if failures and not rows and failures == len(cards):
            raise UberEatsError("Recherche dans les magasins impossible pour le moment.", code="upstream_unavailable",
                                status=502, retry_after=5)
        hints = []
        if not rows:
            hints.append("Aucun article trouvé dans ces magasins. Si le produit est propre à une enseigne, passe "
                         "store_query=<enseigne> (ex. \"mcdonald's\") ou store_ids ; sinon élargis stores ou raccourcis la requête."
                         if not (store_query or store_ids) else
                         "Aucun article ne correspond dans ces magasins : raccourcis la requête ou essaie include_related=true.")
        hints += self._fields_hint(fields, extra=("store",))
        complete = not partial and not failures
        return {"query": query, "location": location, "stores_searched": len(cards), "stores_with_match": with_match,
                "failed_stores": failures or None, "coverage": "catalog" if complete else "partial",
                "hint": " ".join(hints) or None, "count": len(rows), "items": rows}

    async def _items_of(self, card: dict, query: str, matched: dict, point: dict, vertical: str) -> tuple[list[dict], bool]:
        """(items, complete): the store's own catalogue search; Uber's handful of shown products only as a fallback."""
        grocery = self._store_types.get(card["id"]) == "grocery" or vertical in ("grocery", "alcohol")
        try:
            return await self._instore(card["id"], query, point, grocery=grocery), True
        except UberEatsError as exc:
            if exc.status == 404:
                return [], True
            if matched.get(card["id"]):
                return matched[card["id"]], False  # only what Uber showed: flagged as partial coverage
            raise

    # ---- multi-item basket across stores -----------------------------------------------------

    async def basket(self, **kwargs: Any) -> dict[str, Any]:
        if self._heavy >= MAX_HEAVY:
            raise UberEatsError("Trop de comparaisons en cours : chacune interroge Uber Eats une vingtaine de fois. "
                                "Réessayer dans quelques secondes.", code="busy", status=503, retry_after=10)
        self._heavy += 1
        try:
            return await self._basket(**kwargs)
        finally:
            self._heavy -= 1

    async def _basket(self, *, address: str, items: str | list[str], store_ids: list[str] | str | None = None,
                      stores: int = 4, vertical: str = "grocery", open_only: bool = True, pickup: bool = False,
                      include_related: bool = False, offers_only: bool = False) -> dict[str, Any]:
        item_queries = parse_basket_items(items) if isinstance(items, str) else [str(x).strip() for x in items if str(x).strip()]
        if not 1 <= len(item_queries) <= 15:
            raise UberEatsError("items doit contenir entre 1 et 15 articles.", code="invalid_parameter", status=422)
        if isinstance(store_ids, str):
            store_ids = [part.strip() for part in store_ids.split(",") if part.strip()] or None

        point, location = await self.resolve(address)
        origin = (point["latitude"], point["longitude"])
        if store_ids:
            cards = []
            for raw in store_ids[:8]:
                sid = self._store_id(raw)
                card = {"id": sid, **{k: v for k, v in self._store_header(sid).items() if k != "id"}}
                if sid in self._store_points:
                    card["distance_km"] = _km(origin, self._store_points[sid])
                cards.append(card)
        else:
            accept = (lambda c: c["is_open"]) if open_only else (lambda c: True)
            state = await self._search_state(item_queries[0], point, vertical, "recommended", None, None, False, False,
                                             pickup, None, 0, stores, accept)
            cards, _ = self._slice(state, 0, stores, accept)

        async def fetch_one(card: dict, query: str) -> list[dict[str, Any]]:
            grocery = self._store_types.get(card["id"]) == "grocery" or vertical in ("grocery", "alcohol")
            try:
                return await self._instore(card["id"], query, point, grocery=grocery)
            except UberEatsError as exc:
                if exc.status == 404:
                    return []
                raise

        pairs = [(store_idx, item_idx) for store_idx in range(len(cards)) for item_idx in range(len(item_queries))]
        raw_results = await asyncio.gather(*(fetch_one(cards[si], item_queries[ii]) for si, ii in pairs),
                                           return_exceptions=True)

        per_store: list[list[Any]] = [[None] * len(item_queries) for _ in cards]
        for (si, ii), res in zip(pairs, raw_results):
            per_store[si][ii] = res

        ranked_stores: list[dict[str, Any]] = []
        failed_stores = 0
        for card, query_results in zip(cards, per_store):
            if all(isinstance(r, BaseException) for r in query_results):
                failed_stores += 1
                continue
            matched_items: list[dict[str, Any]] = []
            missing_items: list[str] = []
            for q, found in zip(item_queries, query_results):
                if isinstance(found, BaseException):
                    missing_items.append(q)
                    continue
                candidates = self._annotate(self._mark_kinds(card["id"], found), q, include_related)
                candidates = [i for i in candidates if not i.get("sold_out")]
                if offers_only:
                    candidates = [i for i in candidates if i.get("promotion")]
                if not candidates:
                    missing_items.append(q)
                    continue
                best = rank(candidates, "price_asc")[0]
                matched_items.append({
                    "query": q,
                    "id": best["id"],
                    "name": best.get("name"),
                    "price": best.get("price"),
                    "unit_price": best.get("unit_price"),
                    "unit": best.get("unit"),
                    "promotion": best.get("promotion"),
                    "match": best.get("match"),
                })
            total_price = round(sum(i["price"] for i in matched_items if i.get("price") is not None), 2)
            store_ref = {k: card.get(k) for k in ("id", "name", "url", "rating", "eta_min", "eta_max", "distance_km", "is_open")}
            store_ref["type"] = self._type_of(card["id"], None, vertical)
            ranked_stores.append({
                "store": {k: v for k, v in store_ref.items() if v is not None},
                "total_price": total_price,
                "matched_count": len(matched_items),
                "requested_count": len(item_queries),
                "missing_items": missing_items,
                "matched_items": matched_items,
            })

        if failed_stores and not ranked_stores and failed_stores == len(cards):
            raise UberEatsError("Recherche dans les magasins impossible pour le moment.", code="upstream_unavailable",
                                status=502, retry_after=5)

        ranked_stores.sort(key=lambda s: (-s["matched_count"], s["total_price"]))
        hint = None
        if not ranked_stores:
            hint = "Aucun magasin trouvé autour de cette adresse pour ce panier."
        elif all(s["matched_count"] == 0 for s in ranked_stores):
            hint = "Aucun article trouvé dans ces magasins : essaie des mots plus courts ou include_related=true."
        return {
            "location": location,
            "requested_items": item_queries,
            "stores_searched": len(cards),
            "failed_stores": failed_stores or None,
            "hint": hint,
            "count": len(ranked_stores),
            "stores": ranked_stores,
        }


def rank(items: list[dict], sort: str) -> list[dict]:
    """Order items. Price sorts run inside each `match` level (exact first), so "Sauce pour les frites" at 0,30 € never
    comes before real fries; unit price sorts also group by unit and put suspect unit prices last."""
    def level(i):
        return P.MATCH_RANK.get(i.get("match"), 0)

    def price(i, sign=1):
        return i.get("price") is None, sign * (i.get("price") or 0)

    if sort == "price_asc":
        return sorted(items, key=lambda i: (level(i), *price(i)))
    if sort == "price_desc":
        return sorted(items, key=lambda i: (level(i), *price(i, -1)))
    if sort == "unit_price_asc":
        return sorted(items, key=lambda i: (level(i), i.get("unit_price") is None, bool(i.get("unit_price_suspect")),
                                            i.get("unit") or "", i.get("unit_price") or 0))
    return sorted(items, key=level)


def to_offset(meta: dict) -> int | None:
    return P.to_int(meta.get("offset"))
