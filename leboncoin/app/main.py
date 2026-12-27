from collections import deque
import logging
import secrets
import threading
import time
from contextlib import asynccontextmanager
from typing import Any, Literal

import anyio
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.routing import Route

from app.config import Settings, get_settings
from app.lbc_client import LeboncoinClient, LeboncoinError, LeboncoinInvalid, LeboncoinNotFound
from app.mcp_tools import build_mcp


logger = logging.getLogger(__name__)


def _valid_key(supplied: str | None, configured: str) -> bool:
    return bool(supplied and configured and secrets.compare_digest(supplied.encode(), configured.encode()))


def require_api_key(
    x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    current_settings: Settings = Depends(get_settings),
) -> None:
    if not (current_settings.api_key or current_settings.connector_key):
        raise HTTPException(status_code=500, detail="API_KEY is not configured")
    if not (_valid_key(x_api_key, current_settings.api_key) or _valid_key(x_api_key, current_settings.connector_key)):
        raise HTTPException(status_code=401, detail="Invalid API key")


def create_app(app_settings: Settings, client: LeboncoinClient | None = None) -> FastAPI:
    lbc_client = client if client is not None else LeboncoinClient(app_settings)
    mcp = build_mcp(lbc_client)
    mcp_app = mcp.streamable_http_app()

    rate_lock = threading.Lock()
    rate_window: deque[float] = deque()

    def check_rate_limit() -> bool:
        limit = app_settings.rate_limit
        if limit <= 0:
            return True
        now = time.monotonic()
        cutoff = now - 60.0
        with rate_lock:
            while rate_window and rate_window[0] <= cutoff:
                rate_window.popleft()
            if len(rate_window) >= limit:
                return False
            rate_window.append(now)
            return True

    def verify_key(x_api_key: str | None = Header(default=None, alias="X-API-Key")) -> None:
        if not (app_settings.api_key or app_settings.connector_key):
            raise HTTPException(status_code=500, detail="API_KEY is not configured")
        if not (_valid_key(x_api_key, app_settings.api_key) or _valid_key(x_api_key, app_settings.connector_key)):
            raise HTTPException(status_code=401, detail="Invalid API key")
        if not check_rate_limit():
            raise HTTPException(status_code=429, detail="Rate limit exceeded")

    class AuthenticatedMcp:
        async def __call__(self, scope, receive, send):
            request = Request(scope, receive)
            supplied = request.headers.get("X-API-Key")
            if not (_valid_key(supplied, app_settings.connector_key) or _valid_key(supplied, app_settings.api_key)):
                response = JSONResponse({"ok": False, "error": "Invalid API key"}, status_code=401)
                await response(scope, receive, send)
                return
            if not check_rate_limit():
                response = JSONResponse({"ok": False, "error": "Rate limit exceeded"}, status_code=429)
                await response(scope, receive, send)
                return
            await mcp_app(scope, receive, send)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not (app_settings.api_key or app_settings.connector_key):
            raise RuntimeError("API_KEY or LBC_CONNECTOR_KEY is not configured")
        if app_settings.lbc_warm_on_start:
            threading.Thread(target=lbc_client.warm, name="lbc-warm", daemon=True).start()
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await anyio.to_thread.run_sync(lbc_client.close)

    app = FastAPI(
        title="Self-hosted Leboncoin Search API",
        version="1.2.0",
        docs_url="/docs",
        lifespan=lifespan,
    )

    @app.exception_handler(LeboncoinNotFound)
    async def leboncoin_not_found_handler(_: Request, exc: LeboncoinNotFound) -> JSONResponse:
        return JSONResponse(status_code=404, content={"ok": False, "error": str(exc)})

    @app.exception_handler(LeboncoinInvalid)
    async def leboncoin_invalid_handler(_: Request, exc: LeboncoinInvalid) -> JSONResponse:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc)})

    @app.exception_handler(LeboncoinError)
    async def leboncoin_error_handler(_: Request, exc: LeboncoinError) -> JSONResponse:
        return JSONResponse(status_code=502, content={"ok": False, "error": str(exc)})

    @app.exception_handler(HTTPException)
    async def http_error_handler(_: Request, exc: HTTPException) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"ok": False, "error": str(exc.detail)})

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=422, content={"ok": False, "error": str(exc.errors())})

    @app.exception_handler(Exception)
    async def generic_error_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error: %s", exc)
        return JSONResponse(status_code=500, content={"ok": False, "error": "Internal server error"})

    @app.get("/health")
    async def health() -> dict[str, Any]:
        proxy_count = len(app_settings.proxy_urls())
        return {
            "ok": True,
            "data": {
                "status": "up",
                "proxy_configured": proxy_count > 0,
                "proxy_count": proxy_count,
                "traffic": lbc_client.traffic(),
                "cache": lbc_client.cache_stats(),
                "proxy_pool": lbc_client.pool_stats(),
                "source": "web_fallback" if lbc_client.web_fallback_active() else "api",
            },
        }

    auth = [Depends(verify_key)]

    @app.get("/metadata", dependencies=auth)
    async def metadata() -> dict[str, Any]:
        data = await anyio.to_thread.run_sync(lbc_client.metadata)
        return {"ok": True, "data": data}

    @app.get("/search", dependencies=auth)
    async def search(
        text: str | None = Query(default=None),
        category: str | None = Query(default=None, description="Numeric Leboncoin category ID or name, e.g. sneakers, chaussures, mode."),
        location: str | None = Query(default=None, description="dept:75, region:12, paris, ile_de_france, d_75, r_12, or lat,lng,radius."),
        lat: float | None = Query(default=None),
        lng: float | None = Query(default=None),
        radius: int | None = Query(default=None, ge=1000, le=200000),
        price_min: float | None = Query(default=None, ge=0),
        price_max: float | None = Query(default=None, ge=0),
        owner_type: Literal["private", "pro"] | None = Query(default=None, description="Filter by seller type: private or pro."),
        shippable: bool | None = Query(default=None, description="If true, only return shippable ads."),
        urgent: bool | None = Query(default=None, description="If true, only return urgent ads."),
        sort: str = Query(default="newest", description="newest, oldest, relevance, price_low, price_high."),
        page: int = Query(default=1, ge=1),
        limit: int = Query(default=20, ge=1, le=105),
        url: str | None = Query(default=None, description="Full Leboncoin search URL. Overrides text/category/location filters."),
        include_image: bool = Query(default=False, description="Add only the main image URL."),
        include_images: bool = Query(default=False, description="Add all image URLs. Verbose."),
        include_body: bool = Query(default=False, description="Add ad description/body. Verbose on search."),
        include_owner: bool = Query(default=False, description="Add compact seller info."),
        include_attributes: bool = Query(default=False, description="Add Leboncoin attributes. Verbose."),
        include_coordinates: bool = Query(default=False, description="Add lat/lng in location."),
        debug: bool = Query(default=False, description="Add source/failure diagnostics."),
        raw: bool = Query(default=False),
    ) -> dict[str, Any]:
        data = await anyio.to_thread.run_sync(
            lambda: lbc_client.search(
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
                page=page,
                limit=limit,
                url=url,
                include_image=include_image,
                include_images=include_images,
                include_body=include_body,
                include_owner=include_owner,
                include_attributes=include_attributes,
                include_coordinates=include_coordinates,
                debug=debug,
                raw=raw,
            )
        )
        return {"ok": True, "data": data}

    @app.get("/ad/{ad_id}", dependencies=auth)
    async def get_ad(
        ad_id: int = Path(..., ge=1),
        include_image: bool = Query(default=False, description="Add only the main image URL."),
        include_images: bool = Query(default=False, description="Add all image URLs. Verbose."),
        include_body: bool = Query(default=True, description="Add ad description/body. Enabled by default for detail endpoint."),
        include_owner: bool = Query(default=False),
        include_attributes: bool = Query(default=False),
        include_coordinates: bool = Query(default=False),
        debug: bool = Query(default=False, description="Add source diagnostics."),
        raw: bool = Query(default=False),
    ) -> dict[str, Any]:
        data = await anyio.to_thread.run_sync(
            lambda: lbc_client.ad(
                ad_id,
                include_image=include_image,
                include_images=include_images,
                include_body=include_body,
                include_owner=include_owner,
                include_attributes=include_attributes,
                include_coordinates=include_coordinates,
                debug=debug,
                raw=raw,
            )
        )
        return {"ok": True, "data": data}

    @app.get("/ads", dependencies=auth)
    async def get_ads(
        ids: str = Query(..., description="Comma-separated list of up to 20 Leboncoin ad IDs, e.g. 123,456."),
        include_image: bool = Query(default=False, description="Add only the main image URL."),
        include_images: bool = Query(default=False, description="Add all image URLs. Verbose."),
        include_body: bool = Query(default=True, description="Add ad description/body. Enabled by default for detail endpoint."),
        include_owner: bool = Query(default=False),
        include_attributes: bool = Query(default=False),
        include_coordinates: bool = Query(default=False),
        debug: bool = Query(default=False, description="Add source diagnostics."),
        raw: bool = Query(default=False),
    ) -> dict[str, Any]:
        ad_ids = [part.strip() for part in ids.split(",") if part.strip()]
        data = await anyio.to_thread.run_sync(
            lambda: lbc_client.ads(
                ad_ids,
                include_image=include_image,
                include_images=include_images,
                include_body=include_body,
                include_owner=include_owner,
                include_attributes=include_attributes,
                include_coordinates=include_coordinates,
                debug=debug,
                raw=raw,
            )
        )
        return {"ok": True, "data": data}

    @app.get("/price-stats", dependencies=auth)
    async def price_stats(
        text: str | None = Query(default=None),
        category: str | None = Query(default=None),
        location: str | None = Query(default=None),
        lat: float | None = Query(default=None),
        lng: float | None = Query(default=None),
        radius: int | None = Query(default=None, ge=1000, le=200000),
        price_min: float | None = Query(default=None, ge=0),
        price_max: float | None = Query(default=None, ge=0),
        owner_type: Literal["private", "pro"] | None = Query(default=None, description="Filter by seller type: private or pro."),
        shippable: bool | None = Query(default=None, description="If true, only return shippable ads."),
        urgent: bool | None = Query(default=None, description="If true, only return urgent ads."),
        sort: str = Query(default="newest"),
        page: int = Query(default=1, ge=1),
        limit: int = Query(default=70, ge=1, le=105),
        url: str | None = Query(default=None),
    ) -> dict[str, Any]:
        stats = await anyio.to_thread.run_sync(
            lambda: lbc_client.price_stats(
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
                page=page,
                limit=limit,
                url=url,
                include_image=False,
                include_images=False,
                include_body=False,
                include_owner=False,
                include_attributes=False,
                include_coordinates=False,
                raw=False,
            )
        )
        return {"ok": True, "data": stats.model_dump()}

    app.router.routes.append(Route("/mcp", endpoint=AuthenticatedMcp(), methods=["GET", "POST", "DELETE"]))
    return app


settings = get_settings()
leboncoin = LeboncoinClient(settings)
app = create_app(settings, leboncoin)
