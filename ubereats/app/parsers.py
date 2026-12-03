"""Uber Eats RPC payloads -> compact dicts for an LLM.

Only what helps to choose a store or a dish is kept; the payloads are mostly analytics ids,
presentation trees, image renditions and ordering widgets. Field paths were first mapped by
omkarcloud/uber-eats-scraper (MIT) and re-checked on French answers (localeCode=fr).

Prices arrive as integers of cents (1390 -> 13.90). Absent values stay None and are dropped
from the JSON by the response models.
"""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from typing import Any

from app import refs

_NUM_RE = re.compile(r"\d[\d.,   ]*\d|\d")


# ---- value helpers ----------------------------------------------------------------------

def as_dict(value: Any) -> dict:
    return value if isinstance(value, dict) else {}


def as_list(value: Any) -> list:
    return value if isinstance(value, list) else []


def text(value: Any) -> str | None:
    if isinstance(value, dict):
        value = value.get("text")
    if not isinstance(value, str):
        return None
    value = " ".join(value.replace(" ", " ").replace(" ", " ").split())
    return value or None


def rich_text(node: Any) -> str | None:
    node = as_dict(node)
    if isinstance(node.get("richText"), dict):
        node = node["richText"]
    parts = [as_dict(as_dict(as_dict(e).get("text")).get("text")).get("text") for e in as_list(node.get("richTextElements"))]
    joined = text("".join(p for p in parts if isinstance(p, str)))
    return joined or text(node.get("accessibilityText"))


def money(cents: Any) -> float | None:
    if isinstance(cents, bool) or not isinstance(cents, (int, float)):
        return None
    return round(cents / 100.0, 2)


def to_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = _NUM_RE.search(value)
        if match:
            token = re.sub(r"[   ]", "", match.group(0))
            if "," in token and "." in token:
                token = token.replace(".", "").replace(",", ".") if token.rfind(",") > token.rfind(".") else token.replace(",", "")
            elif "," in token:
                head, _, tail = token.rpartition(",")
                token = f"{head.replace(',', '')}.{tail}" if len(tail) in (1, 2) else token.replace(",", "")
            try:
                return float(token)
            except ValueError:
                return None
    return None


def to_int(value: Any) -> int | None:
    number = to_float(value)
    return int(number) if number is not None else None


def parse_count(value: Any) -> int | None:
    """'10,000+' / '4000+' / 200 -> rounded-down count Uber displays."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, str):
        digits = re.sub(r"[^\d]", "", value)
        return int(digits) if digits else None
    return None


def fold(value: str | None) -> str:
    """Lower-case, accent-free form used for every local text match."""
    # ™ ® © would decompose into "tm"/"r": "BIG MAC™" must match "big mac".
    value = re.sub(r"[\u2122\u00ae\u00a9]", "", (value or "")).casefold()
    value = value.replace("\u0153", "oe").replace("\u00e6", "ae")  # œ == oe, æ == ae
    value = unicodedata.normalize("NFKD", value)
    return "".join(c for c in value if not unicodedata.combining(c))


_LIGATURE_RE = re.compile(r"oe(?=(?:uf|ufs|ur|urs|ud|uds|ux|il|uvre|uvres)\b)", re.I)


def upstream_text(text: str | None) -> str:
    """"oeufs" -> "œufs": Uber matches the ligature spelling far better (more than twice the products)."""
    return _LIGATURE_RE.sub(lambda m: "\u0152" if m.group(0)[0].isupper() else "\u0153", text or "")


def name_matches(query: str | None, name: str | None) -> bool:
    """Does a store's name contain the searched words ("McDonald's" in "McDonald's® (Lisieux)")?"""
    wanted = [t for t in terms(query) if len(t) > 1]
    tokens = set(terms(name))
    return bool(wanted) and all(_term_in(t, tokens) for t in wanted)


def terms(value: str | None) -> list[str]:
    return re.findall(r"[^\W_]+", fold(value))


def _term_in(term: str, tokens: set[str]) -> bool:
    """One query word against a set of name words: equal, plural, prefix, or a typo ("margharita")."""
    base = term.rstrip("sx") if len(term) > 3 else term
    for token in tokens:
        other = token.rstrip("sx") if len(token) > 3 else token
        if base == other:
            return True
        if len(base) >= 4 and len(other) >= 4 and (other.startswith(base) or base.startswith(other)):
            return True
        if len(base) >= 6 and len(other) >= 6 and SequenceMatcher(None, base, other).ratio() >= 0.8:
            return True
    return False


def _product_part(name: str | None) -> str:
    """'Brand - Product (250g)' -> 'Product (250g)'."""
    return (name or "").rsplit(" - ", 1)[-1]


_PACKAGING = {"boite", "pack", "lot", "barquette", "bouteille", "sachet", "paquet", "plateau", "brique", "bocal", "filet",
              "carton", "douzaine", "de", "d", "du", "des", "la", "le", "les", "l", "un", "une"}


def match_level(query: str | None, name: str | None, category: str | None = None) -> str:
    """exact: the product itself ("Lait demi-écrémé", "Grande frite": the name starts with the query or the query
    is at least half of it); name: every word is in the name but it is another product ("Riz au lait",
    "Sauce pour les frites"); partial: words split between name and category ("Margherita" in "Pizzas");
    related: Uber returned it for another reason. Typo tolerant."""
    wanted = terms(query)
    if not wanted:
        return "exact"
    name_tokens = set(terms(name))
    if all(_term_in(t, name_tokens) for t in wanted):
        product = terms(_product_part(name)) or terms(name)
        while len(product) > 1 and product[0] in _PACKAGING:  # "Boîte d'œufs (30)" is eggs, "Pack de 6 yaourts" is yoghurt
            product = product[1:]
        starts = _term_in(wanted[0], {product[0]})
        covered = sum(1 for t in product if any(_term_in(q, {t}) for q in wanted)) / max(len(product), 1)
        return "exact" if starts or covered >= 0.5 else "name"
    both = name_tokens | set(terms(category))
    if all(_term_in(t, both) for t in wanted):
        return "partial"
    return "related"


MATCH_RANK = {"exact": 0, "name": 1, "partial": 2, "related": 3}


def clock(minutes: Any) -> str | None:
    minutes = to_int(minutes)
    if minutes is None or minutes < 0:
        return None
    minutes %= 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def best_image(node: Any) -> str | None:
    if isinstance(node, str):
        return node.strip() or None
    items = node.get("items") if isinstance(node, dict) else node
    best, width = None, -1
    for item in as_list(items):
        item = as_dict(item)
        if item.get("url") and (to_int(item.get("width")) or 0) > width:
            best, width = item["url"], to_int(item.get("width")) or 0
    return best


def _slug_from_action(action: str | None) -> str | None:
    parts = [p for p in (action or "").split("?")[0].split("/") if p]
    if "store" in parts:
        index = parts.index("store")
        if len(parts) > index + 1:
            return parts[index + 1]
    return None


# ---- addresses ---------------------------------------------------------------------------

_ADDRESS_KINDS = {"route", "street", "segment", "locality", "premise", "street_address", "neighborhood", "postal_code",
                  "address", "geography", "sublocality", "administrative_area_level_3"}


def is_address(row: dict) -> bool:
    """mapsSearchV1 also returns businesses and people ("Rocques Marie-Christine"): keep streets and towns."""
    kinds = {str(c).lower() for c in as_list(as_dict(row).get("categories"))}
    return bool(kinds & _ADDRESS_KINDS)


def address_candidate(row: dict) -> dict[str, Any]:
    row = as_dict(row)
    return {"name": text(row.get("addressLine1")), "address": text(row.get("addressLine2")),
            "place_id": text(row.get("id")), "provider": text(row.get("provider"))}


def resolved_location(data: dict, query: str | None = None) -> dict[str, Any]:
    data = as_dict(data)
    address = as_dict(data.get("address"))
    return {
        "query": query,
        "address": text(address.get("eaterFormattedAddress")) or text(address.get("title")),
        "latitude": to_float(data.get("latitude")),
        "longitude": to_float(data.get("longitude")),
    }


# ---- store cards (feed and search) ------------------------------------------------------------

def store_card(store: dict, locale: str = "fr") -> dict[str, Any]:
    store = as_dict(store)
    payload = as_dict(as_dict(store.get("tracking")).get("storePayload"))
    rating_info = as_dict(payload.get("ratingInfo"))
    eta = as_dict(as_dict(payload.get("etdInfo")).get("dropoffETARange"))
    store_id = text(store.get("storeUuid")) or text(payload.get("storeUUID"))
    state = (text(payload.get("storeAvailablityState")) or "").upper()

    is_new = closed = False
    status: list[str] = []
    tags: list[str] = []
    distance = fee = None
    eta_text = None
    for badge in as_list(store.get("meta")) + as_list(store.get("meta3")) + as_list(store.get("meta4")):
        badge = as_dict(badge)
        kind, label = badge.get("badgeType"), text(badge.get("text"))
        if kind == "NEW_STORE":
            is_new = True
        elif kind == "ETD":
            eta_text = label
        elif kind == "DISTANCE":
            distance = to_float(label)
        elif kind == "FARE":
            fee = to_float(as_dict(as_dict(badge.get("badgeData")).get("fare")).get("deliveryFee") or label)
        elif kind in ("CLOSED", "CLOSED_ETA"):
            closed = True
            if label:
                status.append(label)
        elif kind == "EXCLUSIVE_STORE":
            tags.append("exclusive")
        elif label and kind not in ("RATINGS",):
            status.append(label)

    offers = [t for t in (text(as_dict(s).get("text")) for s in as_list(store.get("signposts"))) if t]
    for label in (text(as_dict(b).get("text")) for b in as_list(store.get("meta2"))):
        if label and re.search(r"^(ouvre|ferm|organisez)|organisez à l", label, re.I):
            status.append(label)  # "Ouvre à 18:15 • Organisez à l'avance" is a state, not an offer
            closed = closed or bool(re.match(r"ouvre|ferm", label, re.I))
        elif label and label not in offers:
            offers.append(label)
    for endorsement in as_list(store.get("endorsements")):
        label = text(as_dict(endorsement).get("accessibilityText")) or rich_text(as_dict(endorsement).get("content"))
        if label and label not in tags:
            tags.append(label)

    eta_min, eta_max = to_int(eta.get("min")), to_int(eta.get("max"))
    if eta_min is None and eta_text:
        numbers = [int(n) for n in re.findall(r"\d+", eta_text)]
        if numbers and not re.search(r"\d\s*:\s*\d", eta_text):
            eta_min, eta_max = numbers[0], numbers[-1]
    rating = to_float(text(as_dict(store.get("rating")).get("text")))
    if rating is None and to_float(rating_info.get("storeRatingScore")):
        rating = round(to_float(rating_info.get("storeRatingScore")), 1)
    marker = as_dict(store.get("mapMarker"))
    if state == "STORE_CLOSED":
        closed = True
    too_far = state == "TOO_FAR_TO_DELIVER" or None
    return {
        "id": store_id,
        "name": text(store.get("title")),
        "url": refs.store_link(store_id, _slug_from_action(text(store.get("actionUrl"))), locale),
        "rating": rating,
        "review_count": parse_count(rating_info.get("ratingCount")),
        "eta_min": eta_min if not closed else None,
        "eta_max": eta_max if not closed else None,
        "is_open": not closed,
        "status": " · ".join(dict.fromkeys(status)) or None,
        "too_far": too_far,
        "distance_km": distance,
        "delivery_fee": fee,
        "is_new": is_new or None,
        "offers": offers or None,
        "tags": tags or None,
        "image": best_image(store.get("image")),
        "latitude": to_float(marker.get("latitude")),
        "longitude": to_float(marker.get("longitude")),
    }


def feed_cards(feed: dict, locale: str = "fr") -> list[dict[str, Any]]:
    """Store cards in feed order. Search pages mix in headers, dividers and, for a chain, a carousel of its
    other locations ("Autres lieux"): carousel stores are kept, the rest skipped."""
    out, seen = [], set()
    for row in as_list(as_dict(feed).get("feedItems")):
        row = as_dict(row)
        stores = [row.get("store") if isinstance(row.get("store"), dict) else as_dict(row.get("miniStoreWithItems")).get("store")]
        if row.get("type") in ("REGULAR_CAROUSEL", "FEATURED_STORES"):
            stores = as_list(as_dict(row.get("carousel") or row.get("payload")).get("stores"))
        for store in stores:
            if not isinstance(store, dict):
                continue
            card = store_card(store, locale)
            if card["id"] and card["id"] not in seen:
                seen.add(card["id"])
                out.append(card)
    return out


# ---- search box ---------------------------------------------------------------------------

def suggestions(rows: list, locale: str = "fr") -> list[dict[str, Any]]:
    out = []
    for row in as_list(rows):
        row = as_dict(row)
        kind = row.get("type")
        if kind == "store" and isinstance(row.get("store"), dict):
            store = row["store"]
            store_id = text(store.get("uuid"))
            out.append({"type": "store", "text": text(row.get("title")) or text(store.get("title")), "store_id": store_id,
                        "url": refs.store_link(store_id, text(store.get("slug")), locale)})
        elif kind in ("text", "textV2", "searchHistoryV2") and text(row.get("title")):
            out.append({"type": "query", "text": text(row.get("title"))})
    return out


_MASCULINE = [(re.compile(r"(ien)ne$"), r"\1"), (re.compile(r"(\u00e9)enne$"), r"\1en"), (re.compile(r"ai(n)e$"), r"ai\1"),
              (re.compile(r"(ai|oi)se$"), r"\1s"), (re.compile(r"cque$"), "c")]


def cuisine_query(title: str) -> str:
    """Uber's French title as a query, adjectives in the masculine: "Indienne" -> "indien" (Uber ranks the Indian
    restaurant first for it, third for the English term "Indian")."""
    word = (text(title) or "").strip()
    if " " in word:
        return word
    lowered = word.lower()
    for pattern, replacement in _MASCULINE:
        if pattern.search(lowered):
            return pattern.sub(replacement, lowered)
    return word


def popular(data: dict) -> dict[str, Any]:
    categories, seen, searches = [], set(), {}
    names = {"ALL": "all", "RESTAURANTS": "restaurants", "SHOP": "grocery", "ALCOHOL": "alcohol"}
    for vertical, rows in as_dict(as_dict(data).get("verticalSearchHomeResults")).items():
        for row in as_list(rows):
            row = as_dict(row)
            title = text(row.get("title"))
            if not title:
                continue
            if row.get("type") == "topCategory" and title not in seen:
                seen.add(title)
                categories.append({"name": title, "query": cuisine_query(title)})
            elif row.get("type") == "searchHistoryV2":
                bucket = searches.setdefault(names.get(vertical, str(vertical).lower()), [])
                if title not in bucket:
                    bucket.append(title)
    return {"categories": categories, "frequent_searches": searches or None}


# ---- menus and catalog -----------------------------------------------------------------------

def _labels(row: dict) -> list[str]:
    labels: list[str] = []
    for overlay in as_list(row.get("imageOverlayElements")):
        payload = as_dict(as_dict(as_dict(overlay).get("element")).get("payload"))
        for tag in as_list(as_dict(payload.get("tagsPayload")).get("tags")):
            labels.append(text(as_dict(tag).get("text")))
    for source in (row.get("endorsement"), row.get("endorsementV2")):
        labels.append(text(as_dict(source).get("text")))
    for tag in as_list(row.get("endorsementTags")):
        labels.append(text(as_dict(tag).get("text")))
    return [label for label in dict.fromkeys(labels) if label and not re.search(r"\d+\s*%\s*\(", label)]


_SIZE_RE = re.compile(r"(?<![\w.,])(?:(\d+)\s*[x×]\s*)?(\d+(?:[.,]\d+)?)\s*(kg|g|ml|cl|l)(?![a-zA-Z])", re.I)
_EGG_RE = re.compile(r"œuf|oeuf|egg", re.I)
_COUNT_RE = re.compile(r"(?:\(|\bx|\bde\s)\s*(\d{1,3})\s*\)?(?!\s*(?:g|kg|ml|cl|l)\b)", re.I)
_MENU_RE = re.compile(r"\b(menus?|best of|maxi best|formules?|happy meal|box|duo|trio)\b", re.I)


def unit_price(name: str | None, price: float | None) -> tuple[float, str] | None:
    """'Nutella (825g)' / 'Lait viva 1l' / 'Coca (6 x 33cl)' -> price per kg or l; eggs '(6)' -> per piece.
    Only when the size is written in the name."""
    if not price or not name:
        return None
    match = _SIZE_RE.search(name)
    if match:
        qty = float(match.group(2).replace(",", ".")) * int(match.group(1) or 1)
        qty, base = {"g": (qty / 1000, "kg"), "kg": (qty, "kg"), "ml": (qty / 1000, "l"), "cl": (qty / 100, "l"),
                     "l": (qty, "l")}[match.group(3).lower()]
        return (round(price / qty, 2), base) if qty > 0 else None
    if _EGG_RE.search(name):
        count = _COUNT_RE.search(name)
        if count and int(count.group(1)) > 0:
            return round(price / int(count.group(1)), 2), "piece"
    return None


def flag_suspect_unit_prices(items: list[dict]) -> None:
    """A unit price far under the median of its unit (a "6 x 1L" priced as one litre) is probably a labelling error."""
    from statistics import median
    by_unit: dict[str, list[float]] = {}
    for item in items:
        if item.get("unit_price") and item.get("unit"):
            by_unit.setdefault(item["unit"], []).append(item["unit_price"])
    for item in items:
        values = by_unit.get(item.get("unit") or "", [])
        if item.get("unit_price") and len(values) >= 4 and item["unit_price"] < 0.4 * median(values):
            item["unit_price_suspect"] = True


def catalog_item(row: dict, category: str | None = None) -> dict[str, Any]:
    """One menu dish or grocery product. `section`/`subsection` are kept for /store/item (not exposed)."""
    row = as_dict(row)
    promo = rich_text(as_dict(as_dict(as_dict(row.get("promoInfo")).get("promoBadge")).get("content")))
    sold_out = bool(row.get("isSoldOut")) or row.get("isAvailable") is False
    tagline = text(as_dict(row.get("priceTagline")).get("text")) or ""
    calories = re.search(r"(\d[\d\s]*)\s*k?cal", tagline, re.I)
    name, price = text(row.get("title")), money(row.get("price"))
    per_unit = unit_price(name, price)
    return {
        "id": text(row.get("uuid")),
        "name": name,
        "price": price,
        "unit_price": per_unit[0] if per_unit else None,
        "unit": per_unit[1] if per_unit else None,
        "kind": "menu" if _MENU_RE.search(f"{name or ''} {category or ''}") else None,
        "category": category,
        "description": text(row.get("itemDescription")),
        "labels": _labels(row) or None,
        "promotion": promo,
        "has_options": True if row.get("hasCustomizations") else None,
        "sold_out": True if sold_out else None,
        "calories": parse_count(calories.group(1)) if calories else None,
        "image": text(row.get("imageUrl")),
        "_product": text(as_dict(row.get("productInfo")).get("productUuid")),
        "_section": text(row.get("sectionUuid")),
        "_subsection": text(row.get("subsectionUuid")),
    }


def catalog_groups(sections: list) -> list[dict[str, Any]]:
    """Catalog sections -> [{id, name, featured, items}] (non-item widgets skipped)."""
    out = []
    for section in as_list(sections):
        section = as_dict(section)
        payload = as_dict(as_dict(section.get("payload")).get("standardItemsPayload"))
        rows = [r for r in as_list(payload.get("catalogItems")) if isinstance(r, dict) and r.get("uuid")]
        if not rows:
            continue
        name = text(as_dict(payload.get("title")).get("text"))
        out.append({
            "id": text(section.get("catalogSectionUUID")),
            "name": name,
            # Horizontal shelves are highlights ("Articles en vedette") that repeat items of real categories.
            "featured": section.get("type") == "HORIZONTAL_GRID",
            "items": [catalog_item(r, name) for r in rows],
        })
    return out


def grocery_aisles(store: dict) -> list[dict[str, Any]]:
    out, seen = [], set()
    for rows in as_dict(as_dict(store).get("aisles")).values():
        for row in as_list(rows):
            payload = as_dict(as_dict(as_dict(row).get("payload")).get("categoryItemPayload"))
            aisle_id, name = text(payload.get("sectionUUID")), text(payload.get("title"))
            if aisle_id and name and aisle_id not in seen:
                seen.add(aisle_id)
                out.append({"id": aisle_id, "name": name})
    return out


def subcategories(data: dict) -> list[dict[str, Any]]:
    out = []
    for row in as_list(as_dict(as_dict(data).get("segmentedControlData")).get("segmentedControlItems")):
        row = as_dict(row)
        if text(row.get("uuid")):
            out.append({"id": text(row.get("uuid")), "name": rich_text(row.get("title"))})
    return out


def merge_spans(spans: list[tuple[int, int]]) -> list[str]:
    """Opening spans in minutes (one per menu, possibly past midnight) -> merged 'HH:MM-HH:MM' ranges."""
    ranges = sorted((start, end + 1440 if end < start else end) for start, end in spans)
    merged: list[list[int]] = []
    for start, end in ranges:
        if merged and start <= merged[-1][1] + 1:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    if len(merged) > 1 and merged[0][0] == 0 and merged[-1][1] >= 1439:
        # 09:00-23:59 + 00:00-03:00 is one evening that runs past midnight.
        merged[-1][1] = max(merged[-1][1], 1440 + merged[0][1])
        merged.pop(0)
    return [f"{clock(start)}-{clock(end)}" for start, end in merged]


def breadcrumb_title(data: dict) -> str | None:
    """Name of the aisle a catalogue page belongs to: the first breadcrumb ("Confiseries"); the next ones are its
    sub-aisles."""
    crumbs = as_list(as_dict(as_dict(data).get("breadcrumbs")).get("breadcrumbItems"))
    return rich_text(as_dict(crumbs[0]).get("title")) if crumbs else None


def _hours(rows: list) -> list[dict[str, Any]]:
    out = []
    for row in as_list(rows):
        row = as_dict(row)
        spans = []
        for period in as_list(row.get("sectionHours")):
            start, end = to_int(as_dict(period).get("startTime")), to_int(as_dict(period).get("endTime"))
            if start is not None and end is not None:
                spans.append((start, end))
        if text(row.get("dayRange")) and spans:
            out.append({"days": text(row.get("dayRange")), "hours": merge_spans(spans)})
    return out


def store_bundle(store: dict, locale: str = "fr") -> dict[str, Any]:
    """getStoreV1 -> {details, categories, items} kept in cache; every store endpoint reads it."""
    store = as_dict(store)
    store_id, slug = text(store.get("uuid")), text(store.get("slug"))
    url = refs.store_link(store_id, slug, locale)
    location = as_dict(store.get("location"))
    info = as_dict(store.get("storeInfoMetadata"))
    rating = as_dict(store.get("rating"))
    raw_rating = as_dict(info.get("rawRatingStats"))
    kind_info = as_dict(store.get("storeMerchantTypeInfo"))
    kind = text(as_dict(kind_info.get("uberMerchantType")).get("type"))
    state = (text(as_dict(info.get("storeAvailablityStatus")).get("state")) or "").upper()
    is_open = store.get("isOpen") if isinstance(store.get("isOpen"), bool) else None
    if state == "STORE_CLOSED":
        is_open = False
    menus = {text(as_dict(s).get("uuid")): as_dict(s) for s in as_list(store.get("sections")) if text(as_dict(s).get("uuid"))}
    multi_menu = len([m for m in menus.values() if text(m.get("title"))]) > 1

    categories: list[dict[str, Any]] = []
    items: dict[str, dict[str, Any]] = {}
    featured: list[tuple[str, dict]] = []
    for section_id, sections in as_dict(store.get("catalogSectionsMap")).items():
        menu_title = text(menus.get(section_id, {}).get("title")) if multi_menu and not kind_info.get("isMultiLevel") else None
        for group in catalog_groups(sections):
            if group["featured"]:
                featured.extend((group["name"], item) for item in group["items"])
                continue
            ids = []
            for item in group["items"]:
                if item["id"] not in items:
                    items[item["id"]] = item
                ids.append(item["id"])
            categories.append({"id": group["id"], "name": group["name"] or "Sélection", "menu": menu_title, "item_count": len(ids),
                               "_items": ids})
    for name, item in featured:
        # A featured item that is in no real category (grocery storefront shelves) still counts.
        if item["id"] not in items:
            items[item["id"]] = item
            category = next((c for c in categories if c["name"] == name), None)
            if category is None:
                category = {"id": None, "name": name or "Sélection", "menu": None, "item_count": 0, "_items": []}
                categories.append(category)
            category["_items"].append(item["id"])
            category["item_count"] += 1

    # Storefront shelves of a supermarket carry no id and many are one-item "Sélection": merge those, and give every shelf a
    # name-based id so that category=<id or name> reaches its items.
    merged, selection = [], None
    for entry in categories:
        if entry["id"] is None and entry["name"] == "Sélection":
            if selection is None:
                selection = entry
                merged.append(entry)
            else:
                selection["_items"] += entry["_items"]
            continue
        merged.append(entry)
    used: set[str] = set()
    for entry in merged:
        if entry["id"] is None:
            slug = re.sub(r"[^a-z0-9]+", "-", fold(entry["name"])).strip("-") or "shelf"
            candidate, n = f"shelf:{slug}", 2
            while candidate in used:
                candidate, n = f"shelf:{slug}-{n}", n + 1
            used.add(candidate)
            entry["id"] = candidate
        entry["item_count"] = len(entry["_items"])
    categories = merged
    promotion = as_dict(store.get("promotion"))
    details = {
        "id": store_id,
        "name": text(store.get("title")),
        "url": url,
        "type": kind.replace("MERCHANT_TYPE_", "").lower() if kind else None,
        "chain": text(as_dict(store.get("parentChain")).get("name")),
        "cuisines": [c for c in (text(c) for c in as_list(store.get("cuisineList"))) if c] or None,
        "price_level": text(store.get("priceBucket")),
        "rating": to_float(rating.get("ratingValue")) or (round(to_float(raw_rating.get("storeRatingScore")), 1)
                                                         if to_float(raw_rating.get("storeRatingScore")) else None),
        "review_count": parse_count(rating.get("reviewCount")) or parse_count(raw_rating.get("ratingCount")),
        "is_open": is_open,
        "status": text(info.get("workingHoursTagline")) or text(store.get("workingHoursTagline")),
        # The store is fetched without a delivery point (one cached answer for every address), so Uber judges
        # the range from the proxy exit IP: "Trop loin pour livrer" would be false. Only time notices are kept.
        "notice": text(as_dict(info.get("storeAvailablityStatus")).get("displayMessage"))
        if state not in ("TOO_FAR_TO_DELIVER", "UNKNOWN") else None,
        "address": text(location.get("address")),
        "postal_code": text(location.get("postalCode")),
        "city": text(location.get("city")),
        "latitude": to_float(location.get("latitude")),
        "longitude": to_float(location.get("longitude")),
        "phone": text(store.get("phoneNumber")),
        "promotion": text(promotion.get("text")) or rich_text(promotion) or None,
        "hours": _hours(store.get("hours")) or None,
        # A supermarket lists its aisles as "menus": they are reported as `aisles` instead.
        "menus": [{"id": mid, "name": text(m.get("title")), "hours": text(m.get("subtitle"))}
                  for mid, m in menus.items() if text(m.get("title"))] if multi_menu and not kind_info.get("isMultiLevel") else None,
        "image": best_image(store.get("heroImageUrls")),
        # Anonymous visitors get null fees from Uber; kept only when it does announce them.
        "fees": {k: v for k, v in {"delivery_fee": to_float(text(as_dict(store.get("fareBadge")).get("text"))),
                                   "service_fee": money(as_dict(store.get("fareInfo")).get("serviceFeeCents"))}.items()
                 if v is not None},
    }
    # A dish sold alone and as a menu shares its name; the same dish listed again (Nouveautés...) with the menu's
    # price is that menu even when its own category says nothing.
    menu_keys = set()
    for category in categories:
        if _MENU_RE.search(category["name"] or ""):
            for item_id in category["_items"]:
                items[item_id]["kind"] = "menu"
                menu_keys.add((fold(items[item_id]["name"]), items[item_id]["price"]))
    for item in items.values():
        if (fold(item["name"]), item["price"]) in menu_keys:
            item["kind"] = "menu"
    is_grocery = bool(kind_info.get("isMultiLevel"))
    return {
        "menu_keys": menu_keys,
        "details": details,
        "is_grocery": is_grocery,
        "aisles": grocery_aisles(store) if is_grocery else [],
        "categories": categories,
        "items": items,
    }


# ---- item details ----------------------------------------------------------------------------

def _options(rows: list, depth: int = 0) -> list[dict[str, Any]]:
    out = []
    for row in as_list(rows):
        row = as_dict(row)
        minimum, maximum = to_int(row.get("minPermitted")), to_int(row.get("maxPermitted"))
        choices = []
        for option in as_list(row.get("options")):
            option = as_dict(option)
            price = money(option.get("price"))
            choices.append({
                "id": text(option.get("uuid")),
                "name": text(option.get("title")),
                "extra_price": price if price else None,
                "sold_out": True if option.get("isSoldOut") else None,
                "options": _options(option.get("childCustomizationList"), depth + 1) or None if depth < 4 else None,
            })
        out.append({
            "name": text(row.get("title")),
            "required": bool(minimum and minimum > 0),
            "min": minimum,
            "max": maximum,
            "choices": choices,
        })
    return out


def item_details(row: dict) -> dict[str, Any]:
    row = as_dict(row)
    base = catalog_item(row)
    images = [u for u in (text(as_dict(i).get("imageUrl")) or text(as_dict(i).get("url")) for i in as_list(row.get("images"))) if u]
    disclaimer = rich_text(row.get("adaptedDisclaimer")) or text(row.get("adaptedDisclaimer"))
    for part in as_list(row.get("productDetailsItems")):
        part = as_dict(part)
        if part.get("type") == "DISCLAIMER" and not disclaimer:
            payload = as_dict(as_dict(part.get("payload")).get("disclaimerPayload"))
            disclaimer = rich_text(payload.get("disclaimer"))
    dietary = [fold(text(label) or text(as_dict(label).get("label")) or text(as_dict(label).get("type")))
               for label in as_list(as_dict(row.get("itemAttributeInfo")).get("dietaryLabels"))]
    unavailable = text(row.get("suspendReason")) if (row.get("isSoldOut") or row.get("suspendUntil")) else None
    base.update({
        "images": images or None,
        "dietary": [d for d in dietary if d] or None,
        "unavailable_reason": unavailable,
        "disclaimer": disclaimer,
        "options": _options(row.get("customizationsList")) or None,
    })
    return base


_DAYS = ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"]


def day_index(label: str) -> int | None:
    folded = fold(label).strip()
    return next((i for i, d in enumerate(_DAYS) if folded.startswith(d[:3])), None)


def _days_of(label: str) -> set[int]:
    folded = fold(label)
    if "tous" in folded:
        return set(range(7))
    days: set[int] = set()
    for part in re.split(r",|\bet\b", folded):
        bounds = [day_index(x) for x in part.split("-") if x.strip()]
        if len(bounds) == 2 and None not in bounds:
            start, end = bounds
            days |= {(start + k) % 7 for k in range(((end - start) % 7) + 1)}
        elif bounds and bounds[0] is not None:
            days.add(bounds[0])
    return days


def open_at(hours: list[dict] | None, weekday: int, minutes: int) -> bool | None:
    """Is the store open at this local weekday (0 = Monday) and minute of day? None when no hours are known."""
    if not hours:
        return None
    def spans(day: int):
        for row in hours:
            if day in _days_of(row.get("days") or ""):
                for span in row.get("hours") or []:
                    start, end = span.split("-")
                    yield (int(start[:2]) * 60 + int(start[3:]), int(end[:2]) * 60 + int(end[3:]))
    for start, end in spans(weekday):
        if (start <= minutes < end) or (end <= start and minutes >= start):
            return True
    return any(end < start and minutes < end for start, end in spans((weekday - 1) % 7))
