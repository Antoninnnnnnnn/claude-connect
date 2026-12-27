from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


ADDRESS_HELP = ("Adresse de livraison obligatoire, avec la commune ou le code postal : texte libre (« 10 rue de Rivoli, Paris »), "
                "coordonnées « lat,lng » (réutiliser latitude,longitude de `location` aux appels suivants) ou « place:<place_id> » "
                "(champ place_id de /address). Une adresse sans commune renvoie address_ambiguous si plusieurs communes correspondent.")
STORE_HELP = "Magasin : lien Uber Eats, id de 22 caractères du lien, ou uuid (champ `id` des résultats)."


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- query models --------------------------------------------------------------------------

class AddressQuery(Strict):
    query: str = Field(min_length=2, max_length=200, description="Adresse ou lieu à compléter, ex. « 12 rue Oberkampf Paris ».")
    limit: int = Field(default=5, ge=1, le=10)


class StoreFilters(Strict):
    address: str = Field(min_length=2, max_length=200, description=ADDRESS_HELP)
    sort: Literal["recommended", "rating", "eta"] = Field(default="recommended", description="recommended, rating (note) ou eta (livré au plus tôt).")
    min_rating: float | None = Field(default=None, description="Note minimale : 3, 3.5, 4, 4.5 ou 5 (filtre Uber Eats).")
    price_level: str | None = Field(default=None, max_length=20, description="Gamme de prix : 1 à 4 ou €, €€, €€€, €€€€ ; plusieurs séparées par des virgules.")
    offers: bool = Field(default=False, description="Seulement les magasins avec une offre en cours (1 acheté = 1 offert, -30 %, etc.).")
    top_rated: bool = Field(default=False, description="Seulement la sélection « Les mieux notés » d'Uber Eats.")
    mode: Literal["delivery", "pickup"] = Field(default="delivery", description="delivery (livraison) ou pickup (à emporter).")
    open_only: bool = Field(default=False, description="Écarte les magasins fermés de la page renvoyée (filtre local).")
    offset: int = Field(default=0, ge=0, le=5000, description="Valeur `next_offset` de la page précédente.")
    include_image: bool = False
    include_coordinates: bool = Field(default=False, description="Ajoute latitude et longitude de chaque magasin.")
    include_fees: bool = Field(default=False, description="Ajoute delivery_fee quand Uber Eats l'annonce (voir fees_note : rare, jamais pour les visiteurs sans compte).")
    max_delivery_fee: float | None = Field(default=None, description="Seulement les magasins dont les frais de livraison sont <= 0, 2 ou 3 € (filtre Uber Eats).")

    @field_validator("min_rating")
    @classmethod
    def _rating(cls, value: float | None) -> float | None:
        if value is not None and value not in (3.0, 3.5, 4.0, 4.5, 5.0):
            raise ValueError("min_rating doit valoir 3, 3.5, 4, 4.5 ou 5")
        return value

    @field_validator("max_delivery_fee")
    @classmethod
    def _fee(cls, value: float | None) -> float | None:
        if value is not None and value not in (0.0, 2.0, 3.0):
            raise ValueError("max_delivery_fee doit valoir 0, 2 ou 3")
        return value

    @field_validator("price_level")
    @classmethod
    def _price(cls, value: str | None) -> str | None:
        if value is None:
            return None
        levels = parse_price_levels(value)
        if not levels:
            raise ValueError("price_level : 1 à 4 ou €..€€€€")
        return ",".join(str(level) for level in levels)


def parse_price_levels(value: str | None) -> list[int] | None:
    if not value:
        return None
    levels = []
    for part in re.split(r"[,;\s]+", value.strip()):
        if not part:
            continue
        level = len(part) if set(part) <= {"€", "$"} else int(part) if part.isdigit() else 0
        if not 1 <= level <= 4:
            return None
        levels.append(level)
    return sorted(set(levels)) or None


class SearchQuery(StoreFilters):
    query: str = Field(min_length=1, max_length=100, description="Plat, cuisine, enseigne ou produit : « sushi », « McDonald's », « big mac », « lait ».")
    vertical: Literal["all", "restaurants", "grocery", "alcohol"] = Field(
        default="all", description="all, restaurants, grocery (courses) ou alcohol. grocery/alcohol renvoient aussi les produits trouvés dans chaque magasin.")
    limit: int = Field(default=20, ge=1, le=80)
    include_items: bool = Field(default=True, description="Produits trouvés dans chaque magasin quand Uber Eats les fournit (courses, alcool).")
    include_related: bool = Field(default=False, description="Garde aussi les produits que Uber Eats renvoie sans rapport avec la recherche (match=related).")


class StoresQuery(StoreFilters):
    limit: int = Field(default=30, ge=1, le=80)


class CategoriesQuery(Strict):
    address: str = Field(min_length=2, max_length=200, description=ADDRESS_HELP)


class SuggestionsQuery(Strict):
    query: str = Field(min_length=1, max_length=100, description="Début de recherche, ex. « sush ».")
    address: str = Field(min_length=2, max_length=200, description=ADDRESS_HELP)


class StoreQuery(Strict):
    store: str = Field(min_length=10, max_length=600, description=STORE_HELP)
    address: str | None = Field(default=None, max_length=200, description="Optionnelle : ajoute `distance_km` depuis cette adresse.")
    include_hours: bool = True
    include_image: bool = False
    fresh: bool = Field(default=False, description="Recharge la carte au lieu du cache de 30 min.")
    include_fees: bool = Field(default=False, description="Ajoute delivery_fee / service_fee quand Uber Eats les annonce (rare : voir fees_note).")
    open_at: str | None = Field(default=None, max_length=30, description="Heure de Paris : « 23:00 », « 23h », « 23h30 » (aujourd'hui) ou « samedi 23h ». Ajoute open_at_check.is_open, calculé depuis les horaires.")


def parse_basket_items(value: str) -> list[str]:
    return [part.strip() for part in value.split(",") if part.strip()]


class ItemsQuery(Strict):
    store: str = Field(min_length=10, max_length=600, description=STORE_HELP)
    category: str | None = Field(default=None, max_length=120, description="Catégorie de la carte ou rayon de supermarché : id ou nom (partiel accepté).")
    subcategory: str | None = Field(default=None, max_length=120, description="Sous-rayon d'un supermarché (avec category) : id ou nom.")
    query: str | None = Field(default=None, min_length=1, max_length=100, description="Recherche dans ce magasin (toute la carte ou tout le catalogue).")
    address: str | None = Field(default=None, max_length=200, description="Optionnelle : point de livraison pour la recherche dans le magasin.")
    price_min: float | None = Field(default=None, ge=0, le=10000)
    price_max: float | None = Field(default=None, ge=0, le=10000)
    available_only: bool = Field(default=False, description="Écarte les articles épuisés.")
    offers_only: bool = Field(default=False, description="Garde uniquement les articles avec une promotion en cours.")
    sort: Literal["menu", "price_asc", "price_desc", "unit_price_asc"] = Field(default="menu", description="menu (ordre de la carte ; avec query : meilleures correspondances d'abord), price_asc, price_desc, ou unit_price_asc (prix au kg/l, courses). Avec query, un tri par prix ne classe que les articles qui correspondent.")
    limit: int = Field(default=30, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=5000, description="Valeur `next_offset` de la page précédente.")
    include_description: bool = Field(default=False, description="Ajoute la description de chaque article (alourdit beaucoup une longue liste).")
    include_image: bool = False
    include_related: bool = Field(default=False, description="Avec query : garde aussi les articles que Uber Eats renvoie sans rapport (match=related).")
    unit: Literal["kg", "l", "piece"] | None = Field(default=None, description="Garde les articles dont le prix unitaire est dans cette unité (courses : évite de mélanger du lait et du fromage).")
    fields: str | None = Field(default=None, max_length=200, description="Champs à garder, séparés par des virgules (id toujours gardé) : ex. name,price,unit_price,match.")


class ItemQuery(Strict):
    item: str = Field(min_length=10, max_length=800, description="Id (uuid) d'un article renvoyé par /store/items ou /search, ou son lien Uber Eats.")
    store: str | None = Field(default=None, max_length=600, description="Magasin de l'article, obligatoire si `item` est un id.")
    include_image: bool = False


class SearchItemsQuery(Strict):
    query: str = Field(min_length=1, max_length=100, description="Plat ou produit, ex. « big mac », « pad thaï », « coca 33cl ».")
    address: str = Field(min_length=2, max_length=200, description=ADDRESS_HELP)
    vertical: Literal["all", "restaurants", "grocery", "alcohol"] = "all"
    stores: int = Field(default=10, ge=1, le=10, description="Nombre de magasins interrogés, dans l'ordre de la recherche Uber Eats (ignoré avec store_ids).")
    per_store: int = Field(default=3, ge=1, le=10, description="Articles gardés par magasin.")
    sort: Literal["relevance", "price_asc", "price_desc", "unit_price_asc"] = Field(default="relevance", description="relevance (meilleures correspondances), price_asc, price_desc ou unit_price_asc (prix au kg/l). Un tri par prix s'applique dans chaque niveau `match` (exact d'abord) sur tous les magasins ; unit_price_asc groupe par unité et met les prix suspects en dernier.")
    unit: Literal["kg", "l", "piece"] | None = Field(default=None, description="Garde les articles dont le prix unitaire est dans cette unité.")
    fields: str | None = Field(default=None, max_length=200, description="Champs à garder, séparés par des virgules (id et store toujours gardés) : ex. name,price,unit_price.")
    price_min: float | None = Field(default=None, ge=0, le=10000)
    price_max: float | None = Field(default=None, ge=0, le=10000)
    offers_only: bool = Field(default=False, description="Garde uniquement les articles avec une promotion en cours.")
    include_related: bool = Field(default=False, description="Garde aussi les articles sans rapport avec la recherche (match=related).")
    exclude_grocery: bool = Field(default=False, description="Écarte les magasins de courses (supermarchés, épiceries) tout en gardant la liste de magasins d'Uber Eats : pour comparer un plat prêt à manger sans les frites surgelées. Le type vient des produits vus : un magasin de type inconnu est gardé.")
    open_only: bool = Field(default=True, description="Ignore les magasins fermés (true par défaut ici, contrairement à /search : une comparaison de prix n'a pas de sens avec un magasin fermé).")
    mode: Literal["delivery", "pickup"] = "delivery"
    include_image: bool = False
    store_query: str | None = Field(default=None, min_length=1, max_length=100, description="Choisit les magasins par cette recherche (nom d'enseigne, ex. « mcdonald's ») au lieu de `query`. Indispensable pour un produit propre à une enseigne.")
    store_ids: str | None = Field(default=None, max_length=1500, description="Magasins précis à comparer (ids ou liens, séparés par des virgules) ; remplace la recherche de magasins.")


class BasketQuery(Strict):
    address: str = Field(min_length=2, max_length=200, description=ADDRESS_HELP)
    items: str = Field(min_length=1, max_length=500, description="Articles du panier séparés par des virgules (1 à 15), ex. « lait,oeufs,pain ».")
    store_ids: str | None = Field(default=None, max_length=1500, description="Magasins précis à comparer (ids ou liens, séparés par des virgules) ; remplace la recherche de magasins.")
    stores: int = Field(default=4, ge=1, le=8, description="Nombre de magasins comparés (1 à 8, ignoré avec store_ids).")
    vertical: Literal["all", "restaurants", "grocery", "alcohol"] = "grocery"
    open_only: bool = Field(default=True, description="Ignore les magasins fermés.")
    pickup: bool = Field(default=False, description="À emporter au lieu de livraison.")
    include_related: bool = Field(default=False, description="Garde aussi les articles sans rapport avec la recherche (match=related).")
    offers_only: bool = Field(default=False, description="Garde uniquement les articles avec une promotion en cours.")

    @field_validator("items")
    @classmethod
    def _items(cls, value: str) -> str:
        parsed = parse_basket_items(value)
        if not 1 <= len(parsed) <= 15:
            raise ValueError("items doit contenir entre 1 et 15 articles séparés par des virgules")
        if any(len(part) > 100 for part in parsed):
            raise ValueError("chaque article doit faire au plus 100 caractères")
        return ",".join(parsed)


# ---- response models -----------------------------------------------------------------------

class Location(BaseModel):
    address: str | None = None
    latitude: float
    longitude: float


class ItemSummary(BaseModel):
    id: str
    name: str | None = None
    price: float | None = Field(default=None, description="Prix affiché en euros, hors options et frais.")
    match: Literal["exact", "name", "partial", "related"] | None = Field(default=None, description="Avec une recherche : exact (c'est le produit : le nom commence par la requête ou en est au moins la moitié), name (le nom contient les mots mais c'est un autre produit : « riz au lait » pour « lait », « sauce pour les frites »), partial (mots répartis entre nom et catégorie), related (renvoyé par Uber Eats sans rapport).")
    unit_price: float | None = Field(default=None, description="Prix au kg, au litre ou à la pièce (œufs), calculé depuis la taille écrite dans le nom (« 1l », « (825g) », « 6 x 33cl », « (6) »).")
    unit: Literal["kg", "l", "piece"] | None = None
    unit_price_suspect: bool | None = Field(default=None, description="true : prix unitaire très inférieur à la médiane de son unité (ex. « 6 x 1L » étiqueté comme 1 L) : probable erreur d'étiquetage, à signaler plutôt qu'à recommander.")
    kind: Literal["menu"] | None = Field(default=None, description="menu : formule/menu composé ; absent pour un article à l'unité. Même nom, prix différents.")
    category: str | None = Field(default=None, description="Section de la carte (restaurant) ou rayon (supermarché). Courses : donné pour les articles renvoyés, jusqu'à 6 rayons par magasin (2 dans /search/items), sinon absent.")
    subcategory: str | None = Field(default=None, description="Sous-rayon d'un supermarché, quand il est connu.")
    description: str | None = None
    labels: list[str] | None = None
    promotion: str | None = None
    has_options: bool | None = Field(default=None, description="true : tailles, suppléments ou menus à choisir (voir /store/item).")
    sold_out: bool | None = None
    calories: int | None = None
    image: str | None = None


class StoreCard(BaseModel):
    id: str
    name: str | None = None
    url: str | None = None
    rating: float | None = None
    review_count: int | None = Field(default=None, description="Nombre d'avis arrondi par Uber Eats (« 1 500+ » -> 1500).")
    eta_min: int | None = Field(default=None, description="Délai de livraison estimé, minutes.")
    eta_max: int | None = None
    is_open: bool
    status: str | None = None
    too_far: bool | None = None
    distance_km: float | None = None
    delivery_fee: float | None = None
    is_new: bool | None = None
    offers: list[str] | None = None
    tags: list[str] | None = None
    image: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    type: Literal["grocery", "restaurant"] | None = Field(default=None, description="grocery (courses) ou restaurant, quand les produits vus le montrent ; absent sinon.")
    name_match: bool | None = Field(default=None, description="true si le nom du magasin contient les mots de la recherche (McDonald's dans McDonald's® (Lisieux)).")
    items: list[ItemSummary] | None = Field(default=None, description="Produits correspondant à la recherche dans ce magasin.")


class SearchData(BaseModel):
    query: str
    location: Location
    fetched_at: str | None = Field(default=None, description="Heure (UTC) de lecture chez Uber Eats : les résultats sont gardés 3 min.")
    fees_note: str | None = None
    count: int
    next_offset: int | None = None
    stores: list[StoreCard]


class StoresData(BaseModel):
    location: Location
    fetched_at: str | None = None
    fees_note: str | None = None
    note: str | None = None
    count: int
    next_offset: int | None = None
    stores: list[StoreCard]


class AddressCandidate(BaseModel):
    name: str | None = None
    address: str | None = None
    place_id: str | None = None


class AddressData(BaseModel):
    query: str
    hint: str | None = None
    count: int
    addresses: list[AddressCandidate]


class PopularCategory(BaseModel):
    name: str
    query: str


class CategoriesData(BaseModel):
    location: Location
    categories: list[PopularCategory]
    frequent_searches: dict[str, list[str]] | None = None


class Suggestion(BaseModel):
    type: Literal["store", "query"]
    text: str | None = None
    store_id: str | None = None
    url: str | None = None


class SuggestionsData(BaseModel):
    query: str
    count: int
    suggestions: list[Suggestion]


class Named(BaseModel):
    id: str | None = None
    name: str | None = None


class MenuCategory(BaseModel):
    id: str | None = None
    name: str | None = None
    menu: str | None = None
    item_count: int


class DayHours(BaseModel):
    days: str
    hours: list[str]


class Menu(BaseModel):
    id: str
    name: str | None = None
    hours: str | None = None


class OpenCheck(BaseModel):
    day: str
    time: str
    is_open: bool | None = Field(default=None, description="null : horaires inconnus.")


class StoreData(BaseModel):
    id: str
    name: str | None = None
    url: str | None = None
    type: str | None = None
    chain: str | None = None
    cuisines: list[str] | None = None
    price_level: str | None = None
    rating: float | None = None
    review_count: int | None = None
    is_open: bool | None = None
    status: str | None = None
    notice: str | None = None
    address: str | None = None
    postal_code: str | None = None
    city: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    distance_km: float | None = None
    phone: str | None = None
    promotion: str | None = None
    hours: list[DayHours] | None = None
    menus: list[Menu] | None = None
    image: str | None = None
    item_count: int
    timezone: str | None = Field(default=None, description="Fuseau des horaires et de open_at (Europe/Paris).")
    open_at_check: OpenCheck | None = None
    fetched_at: str | None = Field(default=None, description="Heure (UTC) de lecture de la fiche (cache 30 min) : is_open et status peuvent dater d'autant.")
    delivery_fee: float | None = None
    service_fee: float | None = None
    fees_note: str | None = None
    categories: list[MenuCategory] | None = None
    aisles: list[Named] | None = None
    storefront: list[MenuCategory] | None = None
    catalog_note: str | None = None


class StoreRef(BaseModel):
    id: str
    name: str | None = None
    url: str | None = None


class ItemsData(BaseModel):
    store: StoreRef
    fetched_at: str | None = None
    hint: str | None = None
    query: str | None = None
    category: Named | None = None
    subcategory: Named | None = None
    subcategories: list[Named] | None = None
    total: int | None = Field(default=None, description="Articles correspondants ; absent quand le rayon a encore des pages non chargées.")
    count: int
    next_offset: int | None = None
    items: list[ItemSummary]


class Choice(BaseModel):
    id: str | None = None
    name: str | None = None
    extra_price: float | None = Field(default=None, description="Supplément en euros ; absent si gratuit.")
    sold_out: bool | None = None
    options: list[OptionGroup] | None = None


class OptionGroup(BaseModel):
    name: str | None = None
    required: bool
    min: int | None = None
    max: int | None = None
    choices: list[Choice]


class ItemDetail(ItemSummary):
    url: str | None = None
    images: list[str] | None = None
    dietary: list[str] | None = None
    unavailable_reason: str | None = None
    disclaimer: str | None = None
    options: list[OptionGroup] | None = None


class ItemData(BaseModel):
    store: StoreRef
    item: ItemDetail


class ItemStore(BaseModel):
    id: str
    type: Literal["grocery", "restaurant"] | None = None
    name: str | None = None
    url: str | None = None
    rating: float | None = None
    eta_min: int | None = None
    eta_max: int | None = None
    distance_km: float | None = None
    is_open: bool | None = None


class FoundItem(ItemSummary):
    store: ItemStore


class SearchItemsData(BaseModel):
    query: str
    location: Location
    stores_searched: int
    stores_with_match: int | None = Field(default=None, description="Magasins où au moins un article correspond.")
    coverage: Literal["catalog", "partial"] | None = Field(default=None, description="catalog : chaque magasin a été cherché dans tout son catalogue ; partial : au moins un magasin n'a donné que les produits montrés par Uber Eats (ou n'a pas répondu), le moins cher peut manquer.")
    failed_stores: int | None = None
    hint: str | None = None
    count: int
    items: list[FoundItem]


class BasketMatchedItem(BaseModel):
    query: str
    id: str
    name: str | None = None
    price: float | None = None
    unit_price: float | None = None
    unit: Literal["kg", "l", "piece"] | None = None
    promotion: str | None = None
    match: Literal["exact", "name", "partial", "related"] | None = None


class BasketStore(BaseModel):
    store: ItemStore
    total_price: float
    matched_count: int
    requested_count: int
    missing_items: list[str]
    matched_items: list[BasketMatchedItem]


class BasketData(BaseModel):
    location: Location
    requested_items: list[str]
    stores_searched: int
    failed_stores: int | None = None
    hint: str | None = None
    count: int
    stores: list[BasketStore]


Choice.model_rebuild()


# Fields shared by several queries that carry no per-class description.
_DEFAULT_DESCRIPTIONS = {
    "limit": "Nombre maximum de résultats renvoyés.",
    "open_only": "Écarte les magasins fermés.",
    "price_max": "Prix maximum en euros.",
    "price_min": "Prix minimum en euros.",
    "include_image": "Ajoute l'URL de l'image.",
    "include_hours": "Ajoute les horaires par jour.",
    "include_description": "Ajoute la description de chaque article (mettre false pour une longue liste).",
    "sort": "Ordre des résultats.",
    "mode": "delivery (livraison) ou pickup (à emporter).",
    "vertical": "Type de magasin : all, restaurants, grocery (courses) ou alcohol.",
    "stores": "Nombre de magasins interrogés.",
    "per_store": "Articles gardés par magasin.",
    "available_only": "Écarte les articles épuisés.",
    "offers_only": "Garde uniquement les articles avec une promotion en cours.",
    "offset": "Valeur next_offset de la page précédente, à reprendre telle quelle.",
}
for _model in list(globals().values()):
    if isinstance(_model, type) and issubclass(_model, BaseModel) and _model not in (BaseModel, Strict):
        for _name, _field in _model.model_fields.items():
            if not _field.description and _name in _DEFAULT_DESCRIPTIONS:
                _field.description = _DEFAULT_DESCRIPTIONS[_name]
        _model.model_rebuild(force=True)
