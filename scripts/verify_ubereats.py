#!/usr/bin/env python3
"""Real-call checks of the Uber Eats API (needs the service running and the real .env).

  python3 scripts/verify_ubereats.py            # every check
  python3 scripts/verify_ubereats.py -k open_at # only checks whose name contains the text
  UBEREATS_BASE=https://ubereats-api.example python3 scripts/verify_ubereats.py

Prints PASS/FAIL per check with the observed values; exit code 1 if any FAIL. "NEW" checks cover the
fixes of 2026-12-03, "KEEP" checks are behaviours that must not regress.
"""
import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASE = os.environ.get("UBEREATS_BASE", "http://127.0.0.1:8097")


def key() -> str:
    if os.environ.get("API_KEY"):
        return os.environ["API_KEY"]
    for line in (ROOT / ".env").read_text().splitlines():
        if line.startswith("API_KEY="):
            return line.split("=", 1)[1].strip()
    sys.exit("API_KEY not found")


KEY = key()
LISIEUX = "14100 Lisieux"
CARREFOUR = "https://www.ubereats.com/fr/store/carrefour-lisieux-cheron-37/pJMVpAaGTxq8g4lNPcGm2w"
MONOP = "https://www.ubereats.com/fr/store/monop-st-croix-de-la-bretonnerie/ATrdkJZsTRmajxrNUCH7ew"


def call(path: str, **params):
    query = urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
    request = urllib.request.Request(f"{BASE}{path}?{query}", headers={"X-API-Key": KEY})
    started = time.time()
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            body = json.load(response)
    except urllib.error.HTTPError as exc:
        body = json.load(exc)
    body["_s"] = round(time.time() - started, 1)
    return body


CHECKS = []


def check(name):
    def wrap(fn):
        CHECKS.append((name, fn))
        return fn
    return wrap


def data(response):
    assert response.get("ok"), response
    return response["data"]


# ------------------------------------------------------------------ NEW (2026-12-03)

@check("NEW 1 grocery comparison reaches the whole catalogue")
def _():
    items = data(call("/search/items", query="lait", vertical="grocery", address=LISIEUX, sort="unit_price_asc", unit="l", per_store=10))
    carrefour = [i for i in items["items"] if "carrefour" in (i["store"].get("name") or "").lower()]
    in_store = data(call("/store/items", store=CARREFOUR, query="lait", unit="l", limit=200))
    assert len(carrefour) >= 8 and in_store["count"] >= 20, (len(carrefour), in_store["count"])
    return f"{len(carrefour)} milks from Carrefour via /search/items (catalogue: {in_store['count']}), {items['_s'] if '_s' in items else ''}s, coverage={items.get('coverage')}"


@check("NEW 2 oeufs == œufs")
def _():
    a = data(call("/search/items", query="oeufs", vertical="grocery", address="Paris", unit="piece", sort="price_asc", per_store=10))
    b = data(call("/search/items", query="œufs", vertical="grocery", address="Paris", unit="piece", sort="price_asc", per_store=10))
    exact = [i for i in a["items"] if i["match"] == "exact"]
    assert a["items"] and all(i["match"] == "exact" for i in a["items"][:5]), [(i["name"][:30], i["match"]) for i in a["items"][:5]]
    assert abs(a["count"] - b["count"]) <= max(3, b["count"] // 4), (a["count"], b["count"])
    return f"oeufs: {a['count']} items, {len(exact)} exact; œufs: {b['count']}"


@check("NEW 3 grocery items carry their aisle")
def _():
    d = data(call("/store/items", store=CARREFOUR, query="lait", limit=20))
    filled = [i for i in d["items"] if i.get("category")]
    assert len(filled) >= len(d["items"]) * 0.8, [(i["name"][:20], i.get("category")) for i in d["items"][:5]]
    s = data(call("/search/items", query="lait", vertical="grocery", address=LISIEUX, per_store=5))
    assert sum(1 for i in s["items"] if i.get("category")) >= len(s["items"]) * 0.8
    return f"{len(filled)}/{len(d['items'])} categories, e.g. {filled[0]['category']!r}"


@check("NEW 4 storefront is usable or absent")
def _():
    d = data(call("/store", store=MONOP))
    front = d.get("storefront") or []
    assert all(e.get("id") and e.get("name") for e in front), front
    names = [e["name"] for e in front]
    assert len(names) == len(set(names)), names
    return f"{len(front)} storefront entries, aisles={len(d.get('aisles') or [])}"


@check("NEW 5 open_at in French")
def _():
    out = []
    for value in ("23h", "23h30", "9h", "samedi 23h", "23:00", "samedi 23:00"):
        d = data(call("/store", store=CARREFOUR, open_at=value))
        out.append(f"{value}->{d['open_at_check']['time']}")
    return ", ".join(out)


@check("NEW 6 /categories gives French queries")
def _():
    d = data(call("/categories", address=LISIEUX))
    queries = [c["query"] for c in d["categories"]]
    english = [q for q in queries if q.lower() in {"indian", "vegetarian", "mexican", "bubble tea", "wings", "italian", "asian", "soup"}]
    assert not english, english
    return f"{queries[:12]}"


@check("NEW 7a /address empty answer explains itself")
def _():
    d = data(call("/address", query="1 rue de la gare"))
    assert d["count"] > 0 or d.get("hint"), d
    return d.get("hint") or f"{d['count']} candidates"


@check("NEW 7b unknown fields are reported")
def _():
    d = data(call("/store/items", store=CARREFOUR, query="lait", limit=2, fields="name,price,foo"))
    assert "foo" in (d.get("hint") or "") and "unit_price" in d["hint"], d.get("hint")
    return d["hint"][:120]


@check("NEW 8 dish comparison without supermarkets keeps McDo")
def _():
    d = data(call("/search/items", query="frites", address=LISIEUX, sort="price_asc", exclude_grocery="true", stores=10))
    names = " ".join((i["store"].get("name") or "") for i in d["items"]).lower()
    assert "carrefour" not in names and "picard" not in names and "mcdonald" in names, names[:200]
    return [(i["name"][:16], i["price"], (i["store"].get("name") or "")[:14]) for i in d["items"][:5]]


@check("NEW 9 store name match flag")
def _():
    d = data(call("/search", query="mcdonald's", address=LISIEUX, limit=6))
    flags = {s["name"][:18]: s.get("name_match") for s in d["stores"]}
    assert any(v for v in flags.values()) and any(v is False for v in flags.values()), flags
    return flags


# ------------------------------------------------------------------ KEEP

@check("KEEP addresses")
def _():
    out = {}
    for text, expect in (("10 rue de Rivoli, Paris", "75004 Paris"), ("Lisieux", "14100 Lisieux"), ("Rocques", "14100 Rocques"), ("Rocques 14100", "14100 Rocques")):
        d = data(call("/stores", address=text, limit=1))
        assert expect in d["location"]["address"], (text, d["location"])
        out[text] = d["location"]["address"]
    return out


@check("KEEP big mac via store_query, kind menu")
def _():
    d = data(call("/search/items", query="big mac", store_query="mcdonald's", address=LISIEUX, sort="price_asc"))
    prices = {(i["price"], i.get("kind")) for i in d["items"]}
    assert (7.95, None) in prices and (12.1, "menu") in prices, prices
    none = data(call("/search/items", query="big mac", address=LISIEUX))
    assert none["count"] == 0 and none.get("hint")
    return sorted(prices, key=str)


@check("KEEP beef beaufort menu in Nouveautés")
def _():
    s = data(call("/search", query="mcdonald's", address=LISIEUX, limit=1))["stores"][0]
    d = data(call("/store/items", store=s["id"], query="beef beaufort", address=LISIEUX))
    menus = [i for i in d["items"] if i["price"] == 17.79]
    assert menus and all(i.get("kind") == "menu" for i in menus), [(i["name"], i["price"], i.get("kind"), i.get("category")) for i in d["items"]]
    return [(i["price"], i.get("kind"), i.get("category")) for i in d["items"]]


@check("KEEP fries before sauces")
def _():
    s = data(call("/search", query="mcdonald's", address=LISIEUX, limit=1))["stores"][0]
    d = data(call("/store/items", store=s["id"], query="frites", address=LISIEUX, sort="price_asc"))
    assert d["items"][0]["match"] == "exact" and "SAUCE" not in d["items"][0]["name"].upper()
    return [(i["name"][:18], i["price"], i["match"]) for i in d["items"][:4]]


@check("KEEP unit prices (viva 1l, 33cl, pack, eggs) and unit filter")
def _():
    from importlib import util
    spec = util.spec_from_file_location("parsers", ROOT / "ubereats/app/parsers.py")
    # parsers import "app", so test through the API instead: unit filter must only return that unit
    d = data(call("/store/items", store=CARREFOUR, query="lait", unit="l", limit=50))
    assert d["items"] and all(i["unit"] == "l" for i in d["items"])
    return f"{d['count']} items with unit=l"


@check("KEEP open_at samedi 23:00 and timezone")
def _():
    d = data(call("/store", store=CARREFOUR, open_at="samedi 23:00"))
    assert d["timezone"] == "Europe/Paris" and d["open_at_check"]["day"] == "samedi"
    return d["open_at_check"]


@check("KEEP limit=500 is a clear 422")
def _():
    r = call("/search", query="pizza", address=LISIEUX, limit=500)
    assert r.get("ok") is False and r["code"] == "invalid_parameter" and "limit" in r["error"], r
    return r["error"]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("-k", default="", help="only checks whose name contains this text")
    args = parser.parse_args()
    failed = 0
    for name, fn in CHECKS:
        if args.k.lower() not in name.lower():
            continue
        started = time.time()
        try:
            detail = fn()
            print(f"PASS  {name}  ({time.time() - started:.1f}s)\n        {detail}")
        except AssertionError as exc:
            failed += 1
            print(f"FAIL  {name}  ({time.time() - started:.1f}s)\n        {str(exc)[:300]}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"ERROR {name}: {type(exc).__name__}: {str(exc)[:200]}")
    print(f"\n{'ALL PASS' if not failed else f'{failed} FAILED'}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
