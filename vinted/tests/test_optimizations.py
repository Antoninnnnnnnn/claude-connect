"""Tests for /catalog early stream-cut and separated LRU caches."""

import asyncio
from contextlib import asynccontextmanager

import httpx

from app.vinted_client import VintedClient


class FakeStreamResponse:
    def __init__(self, chunks: list[bytes], url: str = "https://www.vinted.fr/catalog?search_text=nike"):
        self._chunks = chunks
        self.status_code = 200
        self.has_redirect_location = False
        self.headers = {"content-type": "text/html; charset=utf-8", "content-encoding": "gzip"}
        self.url = httpx.URL(url)
        self.num_bytes_downloaded = 0
        self.chunks_read = 0

    async def aiter_bytes(self):
        for chunk in self._chunks:
            self.chunks_read += 1
            self.num_bytes_downloaded += len(chunk)
            yield chunk


class FakeHttpClient:
    def __init__(self, response: FakeStreamResponse):
        self._response = response

    @asynccontextmanager
    async def stream(self, method: str, url):
        yield self._response

    async def aclose(self):
        pass


def test_catalog_early_stop_skips_trailing_hydration_chunks(settings):
    async def run():
        chunks = [
            b'<html><body><div data-testid="grid-item"><div data-testid="product-item-id-123">card</div></div>',
            b'<a data-testid="catalog-pagination--next-page" href="/catalog?page=2">next</a><foo',
            b'ter class="site-footer">end</footer>',
            b'<script>self.__next_f.push("HUGE_HYDRATION_1")</script>',
            b'<script>self.__next_f.push("HUGE_HYDRATION_2")</script>',
        ]
        resp = FakeStreamResponse(chunks)
        client = VintedClient(settings)
        client._client = FakeHttpClient(resp)
        body, _ = await client._request_page("https://www.vinted.fr", "/catalog", (("search_text", "nike"),), stop_on_catalog_footer=True)
        assert resp.chunks_read == 3
        assert b"HUGE_HYDRATION" not in body
        assert client.health_status()["traffic"]["early_stops"] == 1

    asyncio.run(run())


def test_catalog_early_stop_handles_empty_state(settings):
    async def run():
        chunks = [
            b'<html><body><div data-testid="search-empty-state">nothing</div><footer>end</footer>',
            b'<script>HUGE_TRAILING_CHUNK</script>',
        ]
        resp = FakeStreamResponse(chunks)
        client = VintedClient(settings)
        client._client = FakeHttpClient(resp)
        body, _ = await client._request_page("https://www.vinted.fr", "/catalog", stop_on_catalog_footer=True)
        assert resp.chunks_read == 1
        assert b"HUGE_TRAILING_CHUNK" not in body
        assert client.health_status()["traffic"]["early_stops"] == 1

    asyncio.run(run())


def test_catalog_early_stop_guard_does_not_cut_if_footer_precedes_items(settings):
    """If Vinted ever switches /catalog to React Suspense streaming (<footer> first, items later),
    we must keep reading the full response rather than returning an empty page."""
    async def run():
        chunks = [
            b"<html><body><footer>shell footer</footer>",
            b'<div hidden id="S:1"><div data-testid="product-item-id-999">streamed item</div></div>',
            b"</body></html>",
        ]
        resp = FakeStreamResponse(chunks)
        client = VintedClient(settings)
        client._client = FakeHttpClient(resp)
        body, _ = await client._request_page("https://www.vinted.fr", "/catalog", stop_on_catalog_footer=True)
        assert resp.chunks_read == 3
        assert b"product-item-id-999" in body
        assert client.health_status()["traffic"]["early_stops"] == 0

    asyncio.run(run())


def test_catalog_full_read_when_early_stop_disabled(settings):
    async def run():
        chunks = [
            b'<html><body><div data-testid="product-item-id-1">x</div><footer>end</footer>',
            b'<script>TAXONOMY_TREE</script>',
        ]
        resp = FakeStreamResponse(chunks)
        client = VintedClient(settings)
        client._client = FakeHttpClient(resp)
        body, _ = await client._request_page("https://www.vinted.fr", "/catalog", stop_on_catalog_footer=False)
        assert resp.chunks_read == 2
        assert b"TAXONOMY_TREE" in body

    asyncio.run(run())


def test_separate_caches_prevent_search_burst_from_evicting_items_and_references(settings):
    async def run():
        settings.vinted_cache_ttl = 120.0
        settings.vinted_search_cache_max_entries = 16
        settings.vinted_item_cache_max_entries = 32
        settings.vinted_reference_cache_max_entries = 16
        client = VintedClient(settings)

        calls = {"ref": 0, "item": 0, "search": 0}

        async def load_ref():
            calls["ref"] += 1
            return "brands-A"

        async def load_item():
            calls["item"] += 1
            return "item-42"

        await client._cached(("brands", "https://www.vinted.fr", "/brands/by_letter/A"), load_ref, ttl=3600)
        await client._cached(("item", "https://www.vinted.fr", 42), load_item, ttl=900)

        # Flood the search cache well beyond its 16-entry cap.
        for i in range(40):
            async def load_s(n=i):
                calls["search"] += 1
                return f"search-{n}"

            await client._cached(("search", "https://www.vinted.fr", i), load_s)

        # Reference and item entries must still be cached (zero extra loads).
        assert await client._cached(("brands", "https://www.vinted.fr", "/brands/by_letter/A"), load_ref, ttl=3600) == "brands-A"
        assert await client._cached(("item", "https://www.vinted.fr", 42), load_item, ttl=900) == "item-42"
        assert calls["ref"] == 1 and calls["item"] == 1
        status = client.health_status()
        assert status["cache"] == {"search": 16, "item": 1, "reference": 1}
        assert status["traffic"]["cache_hits"] == 2

    asyncio.run(run())


def test_parse_catalog_handles_lowercase_french_labels():
    from app.catalog import parse_catalog

    html = (
        b'<div data-testid="grid-item"><div data-testid="product-item-id-123">'
        b'<a data-testid="product-item-id-123--overlay-link" href="/items/123-nike-air">'
        b'<div title="Nike Air Force One, marque: Nike, \xc3\xa9tat: Neuf sans \xc3\xa9tiquette, taille: 44, 40.00 \xe2\x82\xac, 42.70 \xe2\x82\xac"></div>'
        b"</a>"
        b'<p data-testid="product-item-id-123--price-text">40,00 \xe2\x82\xac</p>'
        b'<p data-testid="product-item-id-123--description-subtitle">44 \xc2\xb7 Neuf sans \xc3\xa9tiquette</p>'
        b"</div></div>"
    )
    rows, _, _, _ = parse_catalog(html, "https://www.vinted.fr")
    assert len(rows) == 1
    assert rows[0]["title"] == "Nike Air Force One"
    assert rows[0]["brand"] == "Nike"
    assert rows[0]["size"] == "44"
    assert rows[0]["status"] == "Neuf sans étiquette"
