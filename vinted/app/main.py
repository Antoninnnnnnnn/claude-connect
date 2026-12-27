import logging
import secrets
from contextlib import asynccontextmanager
from typing import Annotated, Any, Generic, Literal, TypeVar

from fastapi import Depends, FastAPI, HTTPException, Path, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from pydantic import BaseModel
from starlette.routing import Route

from app.config import Settings, get_settings
from app.mcp_tools import build_mcp
from app.models import ItemData, ItemIdQuery, ItemsData, ItemsQuery, ItemUrlQuery, PriceStats, SearchData, SearchQuery, StatsQuery
from app.models import BrandsData, BrandsQuery, CatalogsData, CatalogsQuery, SizesData, SizesQuery
from app.vinted_client import VintedClient, VintedError


logger = logging.getLogger(__name__)
T = TypeVar("T")


class Success(BaseModel, Generic[T]):
    ok: Literal[True] = True
    data: T


class Failure(BaseModel):
    ok: Literal[False] = False
    error: str
    code: str
    retry_after: int | None = None


def create_app(settings: Settings, client: VintedClient | None = None) -> FastAPI:
    vinted = client if client is not None else VintedClient(settings)
    mcp = build_mcp(vinted)
    mcp_app = mcp.streamable_http_app()

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        if not (settings.api_key or settings.connector_key):
            raise RuntimeError("VINTED_CONNECTOR_KEY or API_KEY is required")
        await vinted.start()
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            await vinted.close()

    servers = [{"url": str(settings.public_url).rstrip("/")}] if settings.public_url else None
    app = FastAPI(title="Vinted – annonces publiques", version="2.2.0", lifespan=lifespan, servers=servers)
    key_header = APIKeyHeader(name="X-API-Key", scheme_name="VintedKey", auto_error=False)

    def valid_key(supplied: str | None, configured: str) -> bool:
        return bool(supplied and configured and secrets.compare_digest(supplied.encode(), configured.encode()))

    async def require_api_key(supplied: Annotated[str | None, Security(key_header)]) -> None:
        if not (valid_key(supplied, settings.connector_key) or valid_key(supplied, settings.api_key)):
            raise HTTPException(status_code=401, detail="Clé API invalide.")

    class AuthenticatedMcp:
        async def __call__(self, scope, receive, send):
            request = Request(scope, receive)
            if not valid_key(request.headers.get("X-API-Key"), settings.connector_key):
                response = JSONResponse({"detail": "Clé du connecteur Vinted invalide ou absente."}, status_code=401)
                await response(scope, receive, send)
                return
            await mcp_app(scope, receive, send)

    @app.exception_handler(VintedError)
    async def vinted_error_handler(_: Request, exc: VintedError) -> JSONResponse:
        failure = Failure(error=str(exc), code=exc.code, retry_after=exc.retry_after)
        headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after is not None else None
        return JSONResponse(status_code=exc.status, content=failure.model_dump(exclude_none=True), headers=headers)

    @app.exception_handler(HTTPException)
    async def http_error_handler(_: Request, exc: HTTPException) -> JSONResponse:
        code = "invalid_api_key" if exc.status_code == 401 else "http_error"
        return JSONResponse(status_code=exc.status_code, content=Failure(error=str(exc.detail), code=code).model_dump(exclude_none=True))

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields = ", ".join(str(error["loc"][-1]) for error in exc.errors()[:6])
        failure = Failure(error=f"Paramètre invalide : {fields}.", code="invalid_parameter")
        return JSONResponse(status_code=422, content=failure.model_dump(exclude_none=True))

    @app.exception_handler(Exception)
    async def generic_error_handler(_: Request, exc: Exception) -> JSONResponse:
        logger.exception("Vinted connector internal error", exc_info=exc)
        failure = Failure(error="Erreur interne du connecteur.", code="internal_error")
        return JSONResponse(status_code=500, content=failure.model_dump(exclude_none=True))

    @app.get("/health", include_in_schema=False)
    async def health() -> dict[str, Any]:
        return {"ok": True, "data": vinted.health_status()}

    auth = [Depends(require_api_key)]
    errors: dict[int | str, dict[str, Any]] = {
        401: {"model": Failure}, 422: {"model": Failure}, 502: {"model": Failure},
        503: {"model": Failure}, 504: {"model": Failure},
    }

    @app.get("/brands", operation_id="vinted_brands", dependencies=auth, responses=errors,
             response_model=Success[BrandsData], response_model_exclude_none=True)
    async def brands(filters: Annotated[BrandsQuery, Query()]):
        """Recherche les ID de marques par début du nom dans l’annuaire public Vinted. Nike et Nike Air restent distinctes."""
        return {"ok": True, "data": await vinted.brands(**filters.model_dump())}

    @app.get("/catalogs", operation_id="vinted_catalogs", dependencies=auth, responses=errors,
             response_model=Success[CatalogsData], response_model_exclude_none=True)
    async def catalogs(filters: Annotated[CatalogsQuery, Query()]):
        """Recherche des catégories publiques avec leurs ID et chemins, éventuellement dans un rayon parent."""
        return {"ok": True, "data": await vinted.catalogs(**filters.model_dump())}

    @app.get("/sizes", operation_id="vinted_sizes", dependencies=auth, responses=errors,
             response_model=Success[SizesData], response_model_exclude_none=True)
    async def sizes(filters: Annotated[SizesQuery, Query()]):
        """Liste ou résout les tailles communes vérifiées dans une catégorie de vêtements ou chaussures, homme ou femme."""
        return {"ok": True, "data": await vinted.sizes(**filters.model_dump())}

    @app.get("/search", operation_id="vinted_search", dependencies=auth, responses=errors,
             response_model=Success[SearchData], response_model_exclude_none=True)
    async def search(filters: Annotated[SearchQuery, Query()]):
        """Cherche des annonces Vinted actives. Favoris, prix affiché, total avec protection et lien si disponibles."""
        return {"ok": True, "data": await vinted.search(**filters.model_dump())}

    @app.get("/item", operation_id="vinted_item_by_url", dependencies=auth, responses={**errors, 404: {"model": Failure}},
             response_model=Success[ItemData], response_model_exclude_none=True)
    async def get_item_by_url(filters: Annotated[ItemUrlQuery, Query()]):
        """Ouvre une annonce à partir de son lien pour vérifier son prix, son état et sa disponibilité."""
        return {"ok": True, "data": await vinted.item_by_url(**filters.model_dump())}

    @app.get("/item/{item_id}", operation_id="vinted_item_by_id", dependencies=auth, responses={**errors, 404: {"model": Failure}},
             response_model=Success[ItemData], response_model_exclude_none=True)
    async def get_item(
        item_id: Annotated[int, Path(ge=1, le=999999999999999999)],
        filters: Annotated[ItemIdQuery, Query()],
    ):
        """Ouvre une fiche Vinted à partir de son identifiant numérique."""
        return {"ok": True, "data": await vinted.item(item_id, **filters.model_dump())}

    @app.get("/items", operation_id="vinted_items", dependencies=auth, responses=errors,
             response_model=Success[ItemsData], response_model_exclude_none=True)
    async def get_items(filters: Annotated[ItemsQuery, Query()]):
        """Ouvre jusqu'à 20 fiches Vinted en parallèle à partir d'identifiants numériques ou de liens HTTPS."""
        return {"ok": True, "data": await vinted.items(**filters.model_dump())}

    @app.get("/price-stats", operation_id="vinted_price_stats", dependencies=auth, responses=errors,
             response_model=Success[PriceStats], response_model_exclude_none=True)
    async def price_stats(filters: Annotated[StatsQuery, Query()]):
        """Statistiques des prix affichés sur 1 à 3 pages du catalogue, dédoublonnées par ID. Une page de 96 annonces les plus récentes par défaut. Ce ne sont pas des prix de vente constatés."""
        return {"ok": True, "data": await vinted.price_stats(**filters.model_dump())}

    app.router.routes.append(Route("/mcp", endpoint=AuthenticatedMcp(), methods=["GET", "POST", "DELETE"]))
    return app


app = create_app(get_settings())
