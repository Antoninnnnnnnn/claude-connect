from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class SearchFilters(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(default=None, max_length=160, description="Nom, modèle ou référence. Ex. Carhartt Detroit J97.")
    match_terms: str | None = Field(default=None, max_length=100, description="Mots devant tous figurer dans le titre ou la marque, filtrés sur la page demandée uniquement. Ne remplace pas query. Consulter has_next_page même si la liste est vide.")
    exclude_terms: str | None = Field(default=None, max_length=100, description="Mots dont aucun ne doit figurer dans le titre ou la marque, séparés par espaces ou virgules. Ex. style,estilo. Filtrage de la page demandée uniquement.")
    brand: str | None = Field(default=None, max_length=120, description="Nom ajouté au texte, ou identifiants Vinted pour un filtre exact. La fiche /item peut fournir brand_id.")
    size: str | None = Field(default=None, max_length=120, description="Identifiants de tailles Vinted (CSV), pas une taille comme M ou 42.")
    size_label: str | None = Field(default=None, min_length=1, max_length=40, description="Taille commune comme M ou EU 42, avec catalog obligatoire. Ne se combine pas avec size. Résolution vérifiée par rayon ; erreur si inconnue ou ambiguë.")
    condition: str | None = Field(default=None, max_length=160, description="États séparés par virgules (au moins un doit correspondre) : new ou new_with_tags = 6, new_without_tags = 1, very_good = 2, good = 3, satisfactory = 4. Exemple : very_good,good.")
    price_min: float | None = Field(default=None, ge=0, le=100_000, description="Prix affiché, hors protection et port.")
    price_max: float | None = Field(default=None, ge=0, le=100_000, description="Prix affiché, hors protection et port.")
    catalog: str | None = Field(default=None, max_length=120, description="Identifiants de catégories Vinted (CSV). La fiche /item peut fournir category_ids.")
    order: Literal["newest", "newest_first", "relevance", "price_low", "price_high", "price_low_to_high", "price_high_to_low"] = "newest"
    domain: str | None = Field(default=None, max_length=40, description="Marché : fr, de, it, es. France par défaut. Ne filtre pas le pays du vendeur.")


SearchLimit = Annotated[int, Field(ge=1, le=96)]


class SearchQuery(SearchFilters):
    per_page: SearchLimit = 20
    page: int = Field(default=1, ge=1, le=200)
    include_photo: bool = False
    include_seller: bool = False
    include_delivery: bool = Field(
        default=False,
        description="Ajoute shipping_price et final_price aux 10 premières annonces (une requête fiche par annonce, ~1,2 s chacune).",
    )
    price_server: bool = Field(
        default=False,
        description="Envoie price_min/price_max à Vinted au lieu de filtrer en local. Utile pour découper une recherche de plus de 960 annonces par tranche de prix.",
    )
    fresh: bool = Field(
        default=False,
        description="Ignore le cache local de 120 s et force une page neuve via une variante neutre de l'URL. À réserver aux vrais besoins.",
    )
    fields: str | None = Field(
        default=None,
        max_length=200,
        description="Champs à garder par annonce, séparés par des virgules (id toujours gardé). Ex. title,price,url.",
    )
    raw: bool = False


class StatsQuery(SearchFilters):
    per_page: SearchLimit = 96
    pages: int = Field(default=1, ge=1, le=3, description="Nombre maximal de pages à réunir, de 1 à 3, avec dédoublonnage par ID.")
    include_comparables: bool = False
    domains: str | None = Field(
        default=None,
        max_length=120,
        description="Comparaison multi-pays : domaines Vinted séparés par des virgules (max 5), ex. fr,de,it,es.",
    )


class ItemOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_photo: bool = False
    include_seller: bool = False


class ItemUrlQuery(ItemOptions):
    url: str = Field(max_length=600, description="Lien HTTPS complet d’une annonce Vinted FR, DE, IT ou ES.")


class ItemIdQuery(ItemOptions):
    domain: str | None = Field(default=None, max_length=40)
    raw: bool = False


class ItemsQuery(ItemOptions):
    ids: str = Field(
        min_length=1,
        max_length=4000,
        description="Jusqu'à 20 identifiants numériques ou liens HTTPS d'annonces Vinted, séparés par des virgules.",
    )
    domain: str | None = Field(default=None, max_length=40, description="Marché pour les identifiants numériques : fr, de, it, es. France par défaut.")
    fields: str | None = Field(
        default=None,
        max_length=200,
        description="Champs à garder par annonce, séparés par des virgules (id toujours gardé). Ex. title,price,final_price.",
    )


class BrandsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str = Field(min_length=1, max_length=80, description="Début du nom de marque, sans distinction de casse ni accents.")
    limit: int = Field(default=20, ge=1, le=50)
    domain: str | None = Field(default=None, max_length=40)


class CatalogsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    query: str | None = Field(default=None, min_length=1, max_length=80, description="Mots recherchés dans le nom ou le chemin de la catégorie.")
    parent_id: int | None = Field(default=None, ge=1, description="Limite aux descendants de cette catégorie.")
    limit: int = Field(default=20, ge=1, le=50)
    domain: str | None = Field(default=None, max_length=40)


class SizesQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    catalog: int = Field(ge=1, description="Catégorie précise de vêtements ou chaussures, homme ou femme.")
    query: str | None = Field(default=None, min_length=1, max_length=40, description="Taille commune exacte, par exemple M, 42,5 ou EU 42.")
    domain: str | None = Field(default=None, max_length=40)


class BrandOption(BaseModel):
    id: int
    name: str
    url: str


class BrandsData(BaseModel):
    brands: list[BrandOption]
    count: int
    has_more: bool
    source: str = "public_brand_directory"
    match: str = "prefix"
    observed_at: str


class CatalogOption(BaseModel):
    id: int
    name: str
    parent_id: int
    path: list[str]


class CatalogsData(BaseModel):
    catalogs: list[CatalogOption]
    count: int
    has_more: bool
    source: str = "public_catalog_tree"
    observed_at: str


class SizeOption(BaseModel):
    id: int
    label: str


class SizesData(BaseModel):
    sizes: list[SizeOption]
    catalog: int
    path: list[str]
    group_id: int
    coverage: str = "common_sizes"
    source: str = "verified_reference"
    reference_checked_at: str = "2026-11-15"
    taxonomy_observed_at: str


class SearchResult(BaseModel):
    id: int | None = None
    title: str | None = None
    brand: str | None = None
    size: str | None = None
    condition: str | None = None
    description: str | None = None
    category: str | None = None
    category_leaf: str | None = None
    categories: list[str] | None = None
    category_ids: list[int] | None = None
    color: str | None = None
    brand_id: int | None = None
    price: float | None = None
    currency: str | None = None
    total_item_price: float | None = None
    shipping_price: float | None = None
    shipping_text: str | None = None
    final_price: float | None = None
    final_price_note: str | None = None
    favorite_count: int | None = None
    upload_date: str | None = None
    availability: str | None = None
    status_schema: str | None = None
    service_fee_included: bool | None = None
    url: str | None = None
    photo: str | None = None
    photos: list[str] | None = None
    seller: dict[str, Any] | None = None
    raw: dict[str, Any] | None = Field(default=None)


class DomainPriceStats(BaseModel):
    count: int
    min: float | None = None
    p25: float | None = None
    median: float | None = None
    p75: float | None = None
    max: float | None = None
    currency: str | None = None
    error: str | None = None


class PriceStats(BaseModel):
    count: int
    min: float | None = None
    max: float | None = None
    median: float | None = None
    q1: float | None = None
    q3: float | None = None
    currency: str | None = None
    sample_size: int
    price_basis: str = "active_asking_prices"
    observed_at: str
    observed_until: str | None = None
    pages_requested: int = 1
    pages_fetched: int = 1
    order: str
    comparables: list[SearchResult] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    resolved_filters: dict[str, str] | None = None
    by_domain: dict[str, DomainPriceStats] | None = None


class Pagination(BaseModel):
    page: int
    per_page: int
    count: int
    page_count_observed: int
    has_next_page: bool


class SearchData(BaseModel):
    items: list[SearchResult]
    source: str
    observed_at: str
    pagination: Pagination
    warnings: list[str] | None = None
    raw: dict[str, Any] | None = None
    resolved_filters: dict[str, str] | None = None


class ItemData(BaseModel):
    item: SearchResult
    source: str
    details_available: bool
    observed_at: str
    raw: dict[str, Any] | None = None


class ItemError(BaseModel):
    code: str
    error: str


class ItemsData(BaseModel):
    items: list[SearchResult]
    errors: dict[str, ItemError] = Field(default_factory=dict)
    count: int
    source: str = "item_page"
    observed_at: str
