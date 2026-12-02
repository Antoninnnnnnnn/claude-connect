"""Uber Eats identifiers and links.

A store is named three ways and every endpoint accepts all of them:
  e3d15eee-dd97-43f6-9be4-410d6bb83785                       store uuid
  49FeXt2XQ_ab4kEPa2uDhQ                                     22-char id of store links
  https://www.ubereats.com/fr/store/<slug>/<22-char id>      store link (any locale prefix)
The 22-char id is the uuid's 16 bytes in url-safe base64, so the two convert offline.
An item link adds /<section uuid>/<subsection uuid>/<item uuid> to its store link.

Link formats follow omkarcloud/uber-eats-scraper (MIT), which mapped them first.
"""

from __future__ import annotations

import base64
import re
import uuid as _uuid
from urllib.parse import quote, unquote, urlparse

SITE = "https://www.ubereats.com"

UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_B64_RE = re.compile(r"^[A-Za-z0-9_\-]{22}$")
_LOCALE_RE = re.compile(r"^[a-z]{2}(-[a-z]{2})?$", re.I)
_LATLNG_RE = re.compile(r"^\s*(-?\d{1,2}(?:\.\d+)?)\s*[,;]\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


class RefError(ValueError):
    """An identifier or link the caller passed cannot be read."""


def encode_uuid(value: str | None) -> str | None:
    try:
        return base64.urlsafe_b64encode(_uuid.UUID(str(value)).bytes).decode().rstrip("=")
    except (ValueError, AttributeError, TypeError):
        return None


def decode_uuid(value: str) -> str | None:
    try:
        raw = base64.urlsafe_b64decode(str(value) + "==")
    except (ValueError, TypeError):
        return None
    return str(_uuid.UUID(bytes=raw)) if len(raw) == 16 else None


def store_link(store_id: str | None, slug: str | None = None, locale: str = "fr") -> str | None:
    encoded = encode_uuid(store_id)
    if not encoded:
        return None
    prefix = f"/{locale}" if locale and locale != "us" else ""
    return f"{SITE}{prefix}/store/{quote(slug, safe='') if slug else 'store'}/{encoded}"


def item_link(store_url: str | None, section: str | None, subsection: str | None, item: str | None) -> str | None:
    if not (store_url and section and subsection and item):
        return None
    return f"{store_url}/{section}/{subsection}/{item}"


def _segments(value: str) -> list[str]:
    url = value if value.startswith("http") else "https://" + value.lstrip("/")
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if not (host == "ubereats.com" or host.endswith(".ubereats.com")):
        raise RefError("Lien hors ubereats.com.")
    segments = [unquote(s) for s in parsed.path.split("/") if s]
    if segments and segments[0].lower() != "store" and _LOCALE_RE.match(segments[0]):
        segments = segments[1:]
    return segments


def _is_link(value: str) -> bool:
    return value.lower().startswith(("http://", "https://", "www.ubereats.com", "ubereats.com"))


def _store_from_token(token: str) -> str | None:
    if UUID_RE.match(token):
        return token.lower()
    if _B64_RE.match(token):
        return decode_uuid(token)
    return None


def parse_store(value: str) -> str:
    """Store uuid, 22-char link id or store/item link -> store uuid."""
    value = (value or "").strip()
    if _is_link(value):
        segments = _segments(value)
        if len(segments) < 3 or segments[0].lower() != "store":
            raise RefError("Le lien doit être celui d'un magasin : https://www.ubereats.com/fr/store/<nom>/<id>.")
        value = segments[2]
    store = _store_from_token(value)
    if not store:
        raise RefError("Magasin illisible : passer l'id, l'uuid ou le lien Uber Eats du magasin.")
    return store


def parse_item(value: str) -> dict[str, str | None]:
    """Item uuid or item link -> {item, store, section, subsection} (store/section only from a link)."""
    value = (value or "").strip()
    if _is_link(value):
        segments = _segments(value)
        if len(segments) < 6 or segments[0].lower() != "store" or not all(UUID_RE.match(s) for s in segments[3:6]):
            raise RefError("Le lien doit être celui d'un article : .../store/<nom>/<id>/<section>/<sous-section>/<article>.")
        store = _store_from_token(segments[2])
        if not store:
            raise RefError("Magasin illisible dans le lien de l'article.")
        return {"item": segments[5].lower(), "store": store, "section": segments[3].lower(),
                "subsection": segments[4].lower()}
    if not UUID_RE.match(value):
        raise RefError("Article illisible : passer son id (uuid) ou son lien Uber Eats.")
    return {"item": value.lower(), "store": None, "section": None, "subsection": None}


def parse_latlng(value: str) -> tuple[float, float] | None:
    """'48.8676,2.3640' -> (lat, lng); anything else -> None (treated as an address)."""
    match = _LATLNG_RE.match(value or "")
    if not match:
        return None
    lat, lng = float(match.group(1)), float(match.group(2))
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        raise RefError("Coordonnées hors limites.")
    return lat, lng
