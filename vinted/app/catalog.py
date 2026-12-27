import re
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser


PRODUCT_ID = re.compile(r"product-item-id-([0-9]+)")
MONEY = re.compile(r"(?:(\d[\d\s.,]*)\s*(?:€|EUR)|(?:€|EUR)\s*(\d[\d\s.,]*))\s*$", re.IGNORECASE)


def euro_amount(text: str | None) -> float | None:
    match = MONEY.search((text or "").strip())
    if not match:
        return None
    number = re.sub(r"\s+", "", match[1] or match[2])
    if "," in number and "." in number:
        # The last separator is the decimal one (1.234,50 or 1,234.50).
        dec = "," if number.rfind(",") > number.rfind(".") else "."
        thousands = "." if dec == "," else ","
        number = number.replace(thousands, "").replace(dec, ".")
    elif "," in number:
        number = number.replace(",", ".")
    return float(number) if re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,2})?", number) else None


def parse_catalog(html: bytes, base_url: str) -> tuple[list[dict], bool, bool, set[str]]:
    tree = LexborHTMLParser(html)
    rows = []
    seen = set()

    for card in tree.css('[data-testid="grid-item"] [data-testid^="product-item-id-"]'):
        prefix = card.attributes.get("data-testid", "")
        match = PRODUCT_ID.fullmatch(prefix)
        if not match or match[1] in seen:
            continue

        def field(suffix: str):
            return card.css_first(f'[data-testid="{prefix}--{suffix}"]')

        def value(node):
            return node.text(separator=" ", strip=True) if node else None

        link = field("overlay-link")
        title = link.attributes.get("title") if link else None
        if link and not title:
            # Vinted moved the accessible title from the <a> to a child <div title=...>,
            # and also exposes it in a hidden span and the image alt.
            child = link.css_first("[title]")
            title = child.attributes.get("title") if child else None
            if not title:
                img = card.css_first(f'[data-testid="{prefix}--image--img"]')
                title = img.attributes.get("alt") if img else None
        url = urlsplit(urljoin(base_url, link.attributes.get("href", ""))) if link else None
        if not title or not url or url.netloc != urlsplit(base_url).netloc or url.scheme != "https":
            continue
        if not re.fullmatch(rf"/items/{match[1]}(?:-[^/]+)?/?", url.path):
            continue
        price = euro_amount(value(field("price-text")))
        if price is None:
            continue
        # Vinted reuses description-title for the item title when no brand is set.
        # Only a labeled brand in the accessible title identifies a brand reliably.
        brand_label = re.search(
            r",\s*(?:Marque|Brand|Marke|Marca):\s*(.*?)"
            r"(?=,\s*(?:État|Condition|Zustand|Stato|Estado|Taille|Size|Größe|Taglia|Talla):"
            r"|,\s*\d[\d.,\s]*\s*(?:€|EUR)(?:,|$)|$)",
            title,
            re.IGNORECASE,
        )
        brand = (brand_label[1].strip() or None) if brand_label else None
        subtitle = value(field("description-subtitle"))
        size, _, condition = (subtitle or "").rpartition(" · ")
        if not condition or not size:
            # Without a separator Vinted can show either a condition or a size.
            label = re.search(r",\s*(?:État|Condition|Zustand|Stato|Estado):\s*([^,]+)", title, re.IGNORECASE)
            condition = label[1].strip() if label else None
            label = re.search(r",\s*(?:Taille|Size|Größe|Taglia|Talla):\s*([^,]+)", title, re.IGNORECASE)
            size = label[1].strip() if label else ""
        # The accessible title contains the full name followed by labeled details and prices.
        title = re.sub(r"(?:,\s*\d[\d.,\s]*\s*(?:€|EUR))+$", "", title, flags=re.IGNORECASE)
        title = re.split(
            r",\s*(?:Marque|État|Taille|Brand|Condition|Size|Marke|Zustand|Größe|Marca|Stato|Taglia|Estado|Talla):",
            title,
            maxsplit=1,
            flags=re.IGNORECASE,
        )[0]
        image = field("image--img")
        fav = value(card.css_first('[data-testid="favourite-count-text"]'))
        fav = re.sub(r"\s+", "", fav or "")
        rows.append({
            "id": int(match[1]),
            "title": title,
            "brand": brand,
            "size": size or None,
            "status": condition,
            "price": price,
            "currency": "EUR",
            "total_item_price": euro_amount(value(card.css_first('[data-testid="total-combined-price"]'))),
            "favorite_count": int(fav) if fav.isascii() and fav.isdecimal() else None,
            "url": f"{base_url}{url.path}",
            "photo": image.attributes.get("src") if image else None,
        })
        seen.add(match[1])

    empty = tree.css_first('[data-testid="search-empty-state"]') is not None
    next_link = tree.css_first('[data-testid="catalog-pagination--next-page"]')
    more = next_link is not None and bool(next_link.attributes.get("href") or next_link.css_first("a[href]"))
    selected = {
        node.attributes["data-testid"].removeprefix("catalog--selected-filter-")
        for node in tree.css('[data-testid^="catalog--selected-filter-"]')
    }
    return rows, empty, more, selected
