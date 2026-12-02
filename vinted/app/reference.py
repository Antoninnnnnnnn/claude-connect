import json
import re
import unicodedata
from urllib.parse import urljoin, urlsplit

from selectolax.lexbor import LexborHTMLParser


def fold(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(char for char in value if not unicodedata.combining(char))
    return " ".join(re.findall(r"[^\W_]+", value))


def parse_brands(html: bytes, base_url: str) -> list[dict]:
    rows = {}
    for node in LexborHTMLParser(html).css('a[href*="/brand/"]'):
        link = urlsplit(urljoin(base_url, node.attributes.get("href", "")))
        match = re.fullmatch(r"/brand/([1-9][0-9]{0,9})(?:-[^/]+)?/?", link.path)
        name = node.text(separator=" ", strip=True)
        if match and name and link.scheme == "https" and link.netloc == urlsplit(base_url).netloc:
            brand_id = int(match[1])
            rows.setdefault(brand_id, {"id": brand_id, "name": name, "url": f"{base_url}{link.path}"})
    return list(rows.values())


def parse_catalogs(html: bytes) -> dict[int, dict]:
    # Decode public Next.js hydration data as JSON, without evaluating JavaScript.
    decoder = json.JSONDecoder()
    chunks = []
    marker = "self.__next_f.push("
    for node in LexborHTMLParser(html).css("script:not([src])"):
        script = node.text()
        position = script.find(marker)
        if position < 0:
            continue
        try:
            frame, _ = decoder.raw_decode(script[position + len(marker):].lstrip())
        except json.JSONDecodeError:
            continue
        if isinstance(frame, list) and len(frame) > 1 and isinstance(frame[1], str):
            chunks.append(frame[1])
    stream = "".join(chunks)
    marker = '"initialCatalogState":'
    position = stream.find(marker)
    if position < 0:
        return {}
    try:
        state, _ = decoder.raw_decode(stream[position + len(marker):].lstrip())
    except json.JSONDecodeError:
        return {}
    data = state.get("data") if isinstance(state, dict) else None
    catalogs = data.get("catalogs") if isinstance(data, dict) else None
    if not isinstance(catalogs, list):
        return {}
    return {
        row["id"]: {"id": row["id"], "name": row["title"], "parent_id": row["parentId"]}
        for row in catalogs
        if isinstance(row, dict) and type(row.get("id")) is int and row["id"] > 0
        and isinstance(row.get("title"), str) and row["title"].strip()
        and type(row.get("parentId")) is int
    }


def ancestry(catalogs: dict[int, dict], catalog_id: int) -> list[dict]:
    result = []
    seen = set()
    current = catalog_id
    while current in catalogs:
        if current in seen or len(seen) >= 16:
            return []
        seen.add(current)
        row = catalogs[current]
        result.append(row)
        current = row["parent_id"]
    if current not in (-1, 0):
        return []
    return result[::-1]


# Common sizes checked against public Vinted filters. This is deliberately not
# presented as Vinted's complete size taxonomy (children and special sizes differ).
SIZE_ROWS = {
    2050: [(206 + i, label, (label,)) for i, label in enumerate(("XS", "S", "M", "L", "XL", "XXL", "XXXL"))],
    4: [(2 + i, f"{label} / EU {34 + i * 2}", (label, str(34 + i * 2), f"EU {34 + i * 2}"))
        for i, label in enumerate(("XS", "S", "M", "L", "XL", "XXL"))],
    1231: [(776 + i * 2, str(38 + i), (str(38 + i), f"EU {38 + i}")) for i in range(10)]
        + [(783 + i * 2, f"{41 + i},5", (f"{41 + i},5", f"{41 + i}.5", f"EU {41 + i}.5")) for i in range(4)],
    16: [(55 + i, str(35 + i), (str(35 + i), f"EU {35 + i}")) for i in range(8)],
}


def size_group(path: list[dict]) -> int | None:
    return next((row["id"] for row in reversed(path) if row["id"] in SIZE_ROWS), None)


def size_options(group: int, query: str | None = None) -> list[dict]:
    return [
        {"id": size_id, "label": label}
        for size_id, label, aliases in SIZE_ROWS[group]
        if query is None or fold(query) in {fold(alias) for alias in aliases}
    ]
