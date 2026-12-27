from collections import deque
from contextlib import asynccontextmanager
import asyncio
import logging
import secrets
import threading
import time
from typing import Any

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.routing import Route

from app.centrale_client import CentraleClient, CentraleError, CentraleNotFoundError
from app.config import Settings, get_settings
from app.mcp_tools import build_mcp
from app.params import SearchFilters, effective_distance, search_filters_dependency, validate_ranges


logger = logging.getLogger(__name__)
settings = get_settings()
centrale = CentraleClient(settings)
MAX_LIMIT = settings.max_fetchable_limit()


def _valid_key(supplied: str | None, configured: str) -> bool:
    return bool(supplied and configured and secrets.compare_digest(supplied.encode(), configured.encode()))


def _is_authorized(supplied: str | None, current_settings: Settings) -> bool:
    return _valid_key(supplied, current_settings.api_key) or _valid_key(supplied, current_settings.connector_key)


def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    current_settings: Settings = Depends(get_settings),
) -> None:
    if not (current_settings.api_key or current_settings.connector_key):
        raise HTTPException(status_code=500, detail="API_KEY is not configured")
    if not _is_authorized(x_api_key, current_settings):
        raise HTTPException(status_code=401, detail="Invalid API key")


class _SlidingRateLimiter:
    """Optional per-minute rate limiter. Disabled (zero-overhead no-op) when limit <= 0."""

    def __init__(self, limit_per_minute: int):
        self.limit = max(0, int(limit_per_minute))
        self._lock = threading.Lock()
        self._timestamps: deque[float] = deque()

    def check(self) -> None:
        if self.limit <= 0:
            return
        now = time.monotonic()
        cutoff = now - 60.0
        with self._lock:
            while self._timestamps and self._timestamps[0] <= cutoff:
                self._timestamps.popleft()
            if len(self._timestamps) >= self.limit:
                raise HTTPException(status_code=429, detail="Rate limit exceeded")
            self._timestamps.append(now)


def create_app(app_settings: Settings | None = None, client: CentraleClient | None = None) -> FastAPI:
    current_settings = app_settings if app_settings is not None else get_settings()
    active_client = client if client is not None else CentraleClient(current_settings)
    max_limit = active_client.max_fetchable_limit()
    limiter = _SlidingRateLimiter(current_settings.rate_limit)
    mcp = build_mcp(active_client)
    mcp_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not (current_settings.api_key or current_settings.connector_key):
            raise RuntimeError("API_KEY or CENTRALE_CONNECTOR_KEY is not configured")
        await anyio.to_thread.run_sync(active_client.bootstrap)
        if current_settings.centrale_warmup_on_start:
            asyncio.create_task(asyncio.to_thread(active_client.warmup))
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await anyio.to_thread.run_sync(active_client.close)

    application = FastAPI(
        title="Self-hosted La Centrale Search API",
        version="1.2.0",
        docs_url="/docs",
        lifespan=lifespan,
    )

    def require_app_key(
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    ) -> None:
        if not (current_settings.api_key or current_settings.connector_key):
            raise HTTPException(status_code=500, detail="API_KEY is not configured")
        if not _is_authorized(x_api_key, current_settings):
            raise HTTPException(status_code=401, detail="Invalid API key")
        limiter.check()

    class AuthenticatedMcp:
        async def __call__(self, scope, receive, send):
            request = Request(scope, receive)
            if not _is_authorized(request.headers.get("X-API-Key"), current_settings):
                response = JSONResponse(
                    {"detail": "Invalid or missing La Centrale API key."},
                    status_code=401,
                )
                await response(scope, receive, send)
                return
            try:
                limiter.check()
            except HTTPException as exc:
                response = JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
                await response(scope, receive, send)
                return
            await mcp_app(scope, receive, send)

    @application.exception_handler(CentraleNotFoundError)
    async def centrale_not_found_handler(_: Request, exc: CentraleNotFoundError) -> JSONResponse:
        return JSONResponse(status_code=404, content={"ok": False, "error": str(exc)})

    @application.exception_handler(CentraleError)
    async def centrale_error_handler(_: Request, exc: CentraleError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})

    @application.exception_handler(HTTPException)
    async def http_error_handler(_: Request, exc: HTTPException) -> JSONResponse:
        detail = exc.detail
        if not isinstance(detail, str):
            detail = str(detail)
        return JSONResponse(status_code=exc.status_code, content={"ok": False, "error": detail})

    @application.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc.errors())})

    @application.exception_handler(Exception)
    async def generic_error_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error: %s", exc)
        return JSONResponse(status_code=500, content={"ok": False, "error": "Internal server error"})

    @application.get("/health")
    async def health() -> dict[str, Any]:
        return {"ok": True, "data": active_client.health_status()}

    @application.post("/warmup", dependencies=[Depends(require_app_key)])
    async def warmup() -> dict[str, Any]:
        data = await anyio.to_thread.run_sync(active_client.warmup)
        return {"ok": True, "data": data}

    @application.get("/metadata", dependencies=[Depends(require_app_key)])
    async def metadata(
        make: str | None = Query(default=None),
        model: str | None = Query(default=None),
        version: str | None = Query(default=None),
        price_max: float | None = Query(default=None, ge=0),
        zip: str | None = Query(default=None, pattern=r"^\d{5}$"),
        distance_km: int | None = Query(default=None, ge=0),
        distance_bucket: int | None = Query(default=None, ge=0),
        energy: str | None = Query(default=None),
    ) -> dict[str, Any]:
        data = await anyio.to_thread.run_sync(
            lambda: active_client.metadata(
                make=make,
                model=model,
                version=version,
                price_max=price_max,
                zip=zip,
                distance_km=effective_distance(distance_km, distance_bucket),
                energy=energy,
            )
        )
        return {"ok": True, "data": data}

    @application.get("/options", dependencies=[Depends(require_app_key)])
    async def options(
        query: str | None = Query(default=None, description="Option autocomplete prefix (min 2 chars), e.g. clim, camera"),
        make: str | None = Query(default=None),
        model: str | None = Query(default=None),
        version: str | None = Query(default=None),
        price_max: float | None = Query(default=None, ge=0),
        energy: str | None = Query(default=None),
        families: str | None = Query(default=None),
    ) -> dict[str, Any]:
        data = await anyio.to_thread.run_sync(
            lambda: active_client.options(
                query=query,
                make=make,
                model=model,
                version=version,
                price_max=price_max,
                energy=energy,
                families=families,
            )
        )
        return {"ok": True, "data": data}

    @application.get("/makes-models", dependencies=[Depends(require_app_key)])
    async def makes_models(
        query: str | None = Query(default=None, description="Substring filter on make or model name"),
        make: str | None = Query(default=None, description="Filter to a specific make, e.g. RENAULT"),
        families: str | None = Query(default=None),
    ) -> dict[str, Any]:
        data = await anyio.to_thread.run_sync(
            lambda: active_client.makes_models(
                query=query,
                make=make,
                families=families,
            )
        )
        return {"ok": True, "data": data}

    @application.get("/search", dependencies=[Depends(require_app_key)])
    async def search(
        filters: SearchFilters = Depends(search_filters_dependency),
        limit: int = Query(default=20, ge=1, le=max_limit),
        include_image: bool = Query(default=False),
        include_dealer: bool = Query(default=False),
        include_vehicle: bool = Query(default=False),
        debug: bool = Query(default=False),
        raw: bool = Query(default=False),
    ) -> dict[str, Any]:
        validate_ranges(
            filters.price_min,
            filters.price_max,
            filters.year_min,
            filters.year_max,
            filters.mileage_min,
            filters.mileage_max,
        )
        kwargs = filters.client_kwargs()
        data = await anyio.to_thread.run_sync(
            lambda: active_client.search(
                **kwargs,
                limit=limit,
                include_image=include_image,
                include_dealer=include_dealer,
                include_vehicle=include_vehicle,
                debug=debug,
                raw=raw,
            )
        )
        return {"ok": True, "data": data}

    @application.get("/listing/{ref}", dependencies=[Depends(require_app_key)])
    async def get_listing(
        ref: str = Path(..., min_length=3, pattern=r"^[A-Za-z]\d+$"),
        include_image: bool = Query(default=True),
        include_dealer: bool = Query(default=False),
        include_vehicle: bool = Query(default=True),
        include_description: bool = Query(default=False),
        raw: bool = Query(default=False),
        debug: bool = Query(default=False),
    ) -> dict[str, Any]:
        data = await anyio.to_thread.run_sync(
            lambda: active_client.listing(
                ref,
                include_image=include_image,
                include_dealer=include_dealer,
                include_vehicle=include_vehicle,
                include_description=include_description,
                raw=raw,
                debug=debug,
            )
        )
        return {"ok": True, "data": data}

    @application.get("/listings", dependencies=[Depends(require_app_key)])
    async def get_listings(
        refs: str = Query(..., description="Comma-separated listing references, e.g. B104008382,W102941021"),
        include_image: bool = Query(default=True),
        include_dealer: bool = Query(default=False),
        include_vehicle: bool = Query(default=True),
        include_description: bool = Query(default=False),
        raw: bool = Query(default=False),
        debug: bool = Query(default=False),
        max_workers: int = Query(
            default=4,
            ge=1,
            le=8,
            description=(
                "Upper bound on concurrent fetches, itself capped by "
                "CENTRALE_LISTING_MAX_WORKERS. Real throughput stays bounded by upstream "
                "pacing (CENTRALE_MIN_INTERVAL, CENTRALE_WWW_MIN_INTERVAL), so raising "
                "this only helps when most refs are already cached."
            ),
        ),
    ) -> dict[str, Any]:
        ref_list = [part.strip() for part in refs.split(",") if part.strip()]
        data = await anyio.to_thread.run_sync(
            lambda: active_client.listings(
                ref_list,
                max_workers=max_workers,
                include_image=include_image,
                include_dealer=include_dealer,
                include_vehicle=include_vehicle,
                include_description=include_description,
                raw=raw,
                debug=debug,
            )
        )
        return {"ok": True, "data": data}

    @application.get("/price-stats", dependencies=[Depends(require_app_key)])
    async def price_stats(
        filters: SearchFilters = Depends(search_filters_dependency),
        limit: int = Query(default=70, ge=1, le=max_limit),
    ) -> dict[str, Any]:
        validate_ranges(
            filters.price_min,
            filters.price_max,
            filters.year_min,
            filters.year_max,
            filters.mileage_min,
            filters.mileage_max,
        )
        kwargs = filters.client_kwargs()
        kwargs["limit"] = limit
        stats = await anyio.to_thread.run_sync(lambda: active_client.price_stats(**kwargs))
        return {"ok": True, "data": stats.model_dump()}

    application.router.routes.append(
        Route("/mcp", endpoint=AuthenticatedMcp(), methods=["GET", "POST", "DELETE"])
    )
    return application


app = create_app(settings, centrale)
