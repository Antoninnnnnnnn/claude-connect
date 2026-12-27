import logging
import secrets
import time
from collections import deque
from contextlib import asynccontextmanager
from typing import Annotated, Any, Generic, Literal, TypeVar

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel
from starlette.routing import Route

from app.config import Settings, get_settings
from app.mcp_tools import build_mcp, client_args
from app.models import (AddressData, AddressQuery, BasketData, BasketQuery, CategoriesData, CategoriesQuery, ItemData,
                        ItemQuery, ItemsData, ItemsQuery, SearchData, SearchItemsData, SearchItemsQuery, SearchQuery,
                        StoreData, StoreQuery, StoresData, StoresQuery, SuggestionsData, SuggestionsQuery)
from app.ue_client import UberEatsClient, UberEatsError


logger = logging.getLogger(__name__)
T = TypeVar("T")
VERSION = "1.0.0"


class Success(BaseModel, Generic[T]):
    ok: Literal[True] = True
    data: T


class Failure(BaseModel):
    ok: Literal[False] = False
    error: str
    code: str
    retry_after: int | None = None
    candidates: list[dict[str, Any]] | None = None


def create_app(settings: Settings, client: UberEatsClient | None = None) -> FastAPI:
    ubereats = client if client is not None else UberEatsClient(settings)
    mcp = build_mcp(ubereats)
    mcp._mcp_server.version = VERSION
    mcp_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not (settings.api_key or settings.connector_key):
            raise RuntimeError("UBEREATS_CONNECTOR_KEY or API_KEY is required")
        await ubereats.start()
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await ubereats.close()

    servers = [{"url": str(settings.public_url).rstrip("/")}] if settings.public_url else None
    app = FastAPI(title="Uber Eats – recherche", version=VERSION, lifespan=lifespan, servers=servers,
                  description="Recherche en lecture seule sur Uber Eats : magasins autour d'une adresse, cartes, rayons, "
                              "articles et options. Aucune commande, aucun compte.")
    key_header = APIKeyHeader(name="X-API-Key", scheme_name="UberEatsKey", auto_error=False)

    def valid_key(supplied: str | None, configured: str) -> bool:
        return bool(supplied and configured and secrets.compare_digest(supplied.encode(), configured.encode()))

    windows: dict[str, deque] = {}

    def rate_limited(supplied: str) -> int | None:
        """Seconds to wait when this key made more than `rate_limit` calls in the last minute."""
        if not settings.rate_limit:
            return None
        now = time.monotonic()
        window = windows.setdefault(supplied, deque())
        while window and now - window[0] > 60:
            window.popleft()
        if len(window) >= settings.rate_limit:
            return max(1, int(60 - (now - window[0])))
        window.append(now)
        return None

    async def require_api_key(supplied: Annotated[str | None, Security(key_header)]) -> None:
        if not any(valid_key(supplied, k) for k in (settings.connector_key, settings.skill_key, settings.api_key)):
            raise HTTPException(status_code=401, detail="Clé API invalide.")
        wait = rate_limited(supplied)
        if wait is not None:
            raise UberEatsError("Trop d'appels avec cette clé : limite par minute atteinte.", code="rate_limited",
                                status=429, retry_after=wait)

    class AuthenticatedMcp:
        async def __call__(self, scope, receive, send):
            request = Request(scope, receive)
            if not valid_key(request.headers.get("X-API-Key"), settings.connector_key):
                response = JSONResponse(Failure(error="Clé du connecteur Uber Eats invalide ou absente.", code="invalid_api_key")
                                    .model_dump(exclude_none=True), status_code=401)
                await response(scope, receive, send)
                return
            wait = rate_limited(request.headers.get("X-API-Key", ""))
            if wait is not None:
                response = JSONResponse(Failure(error="Trop d'appels avec cette clé : limite par minute atteinte.",
                                                code="rate_limited", retry_after=wait).model_dump(exclude_none=True),
                                        status_code=429, headers={"Retry-After": str(wait)})
                await response(scope, receive, send)
                return
            await mcp_app(scope, receive, send)

    @app.exception_handler(UberEatsError)
    async def ubereats_error_handler(_: Request, exc: UberEatsError) -> JSONResponse:
        failure = Failure(error=str(exc), code=exc.code, retry_after=exc.retry_after, candidates=exc.candidates)
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
        return JSONResponse(status_code=exc.status, content=failure.model_dump(exclude_none=True), headers=headers)

    @app.exception_handler(HTTPException)
    async def http_error_handler(_: Request, exc: HTTPException) -> JSONResponse:
        code = "invalid_api_key" if exc.status_code == 401 else "http_error"
        return JSONResponse(status_code=exc.status_code, content=Failure(error=str(exc.detail), code=code).model_dump(exclude_none=True))

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        details = []
        for error in exc.errors()[:6]:
            field = str(error["loc"][-1])
            message = str(error.get("msg") or "").removeprefix("Value error, ")
            details.append(f"{field} ({message})" if message else field)
        failure = Failure(error=f"Paramètre invalide : {', '.join(details)}.", code="invalid_parameter")
        return JSONResponse(status_code=422, content=failure.model_dump(exclude_none=True))

    @app.exception_handler(Exception)
    async def generic_error_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Uber Eats connector internal error", exc_info=exc)
        failure = Failure(error="Erreur interne du connecteur.", code="internal_error")
        return JSONResponse(status_code=500, content=failure.model_dump(exclude_none=True))

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, Any]:
        return {"ok": True, "data": ubereats.health_status()}

    auth = [Depends(require_api_key)]
    errors: dict[int | str, dict[str, Any]] = {
        401: {"model": Failure}, 404: {"model": Failure}, 422: {"model": Failure}, 429: {"model": Failure}, 502: {"model": Failure},
        503: {"model": Failure}, 504: {"model": Failure},
    }
    common = {"dependencies": auth, "responses": errors, "response_model_exclude_none": True}

    @app.get("/address", operation_id="ubereats_address", response_model=Success[AddressData], **common)
    async def address(params: Annotated[AddressQuery, Query()]):
        """Adresses proposées par Uber Eats pour un texte : vérifier ou préciser une adresse avant une recherche."""
        return {"ok": True, "data": await ubereats.guard(ubereats.addresses(**params.model_dump()))}

    @app.get("/search", operation_id="ubereats_search", response_model=Success[SearchData], **common)
    async def search(params: Annotated[SearchQuery, Query()]):
        """Recherche globale autour d'une adresse : restaurants et magasins pour un plat, une cuisine, une enseigne ou un produit."""
        return {"ok": True, "data": await ubereats.guard(ubereats.search(**client_args(params)))}

    @app.get("/stores", operation_id="ubereats_stores", response_model=Success[StoresData], **common)
    async def stores(params: Annotated[StoresQuery, Query()]):
        """Magasins qui livrent une adresse (ou à emporter), triés et filtrés comme sur le site."""
        return {"ok": True, "data": await ubereats.guard(ubereats.stores(**client_args(params)))}

    @app.get("/categories", operation_id="ubereats_categories", response_model=Success[CategoriesData], **common)
    async def categories(params: Annotated[CategoriesQuery, Query()]):
        """Cuisines populaires et recherches fréquentes à une adresse : chaque `query` se passe à /search."""
        return {"ok": True, "data": await ubereats.guard(ubereats.categories(**params.model_dump()))}

    @app.get("/suggestions", operation_id="ubereats_suggestions", response_model=Success[SuggestionsData], **common)
    async def suggestions(params: Annotated[SuggestionsQuery, Query()]):
        """Complétions de la barre de recherche Uber Eats : recherches et magasins correspondant à un début de mot."""
        return {"ok": True, "data": await ubereats.guard(ubereats.suggestions(**params.model_dump()))}

    @app.get("/store", operation_id="ubereats_store", response_model=Success[StoreData], **common)
    async def store(params: Annotated[StoreQuery, Query()]):
        """Fiche d'un magasin : adresse, note, horaires, ouverture, catégories de la carte ou rayons du supermarché."""
        return {"ok": True, "data": await ubereats.guard(ubereats.store(**params.model_dump()))}

    @app.get("/store/items", operation_id="ubereats_store_items", response_model=Success[ItemsData], **common)
    async def store_items(params: Annotated[ItemsQuery, Query()]):
        """Articles d'un magasin : toute la carte, une catégorie, un rayon de supermarché ou une recherche, avec prix."""
        return {"ok": True, "data": await ubereats.guard(ubereats.store_items(**params.model_dump()))}

    @app.get("/store/item", operation_id="ubereats_item", response_model=Success[ItemData], **common)
    async def item(params: Annotated[ItemQuery, Query()]):
        """Détail d'un article : description, options obligatoires et suppléments avec leurs prix."""
        return {"ok": True, "data": await ubereats.guard(ubereats.item(**params.model_dump()))}

    @app.get("/search/items", operation_id="ubereats_search_items", response_model=Success[SearchItemsData], **common)
    async def search_items(params: Annotated[SearchItemsQuery, Query()]):
        """Cherche un plat ou un produit dans les premiers magasins trouvés et compare leurs prix."""
        return {"ok": True, "data": await ubereats.guard(ubereats.search_items(**client_args(params)))}

    @app.get("/basket", operation_id="ubereats_basket", response_model=Success[BasketData], **common)
    async def basket(params: Annotated[BasketQuery, Query()]):
        """Compare le prix total d'un panier de plusieurs articles entre plusieurs magasins."""
        return {"ok": True, "data": await ubereats.guard(ubereats.basket(**client_args(params)))}

    app.router.routes.append(Route("/mcp", endpoint=AuthenticatedMcp(), methods=["GET", "POST", "DELETE"]))
    return app


app = create_app(get_settings())
