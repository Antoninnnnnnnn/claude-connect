import os
import tempfile

os.environ.setdefault("TRAFFIC_LOG_DIR", tempfile.mkdtemp(prefix="traffic-test-"))

import json  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402
from urllib.parse import unquote  # noqa: E402

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402
from app.ue_client import UberEatsClient  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"


def fixture(name: str) -> dict:
    """A trimmed real answer (localeCode=fr, captured 2026-12-02)."""
    return json.loads((FIXTURES / f"{name}.json").read_text(encoding="utf-8"))


class FakeResponse:
    def __init__(self, status: int, body: bytes, encoding: str = "gzip"):
        self.status_code = status
        self.content = body
        self.headers = {"content-encoding": encoding}
        self.response_size = max(1, len(body) // 8)


class FakeSession:
    """Stands in for one curl_cffi AsyncSession; every call is recorded on the client."""

    def __init__(self, client: "MockUberEats", line: str | None):
        self.client = client
        self.line = line

    async def post(self, url, data=None, headers=None):
        rpc = url.split("/_p/api/")[1].split("?")[0]
        body = json.loads(data)
        cookie = (headers or {}).get("cookie", "")
        point = None
        if "uev2.loc=" in cookie:
            point = json.loads(unquote(cookie.split("uev2.loc=")[1].split(";")[0]))
        call = {"rpc": rpc, "body": body, "point": point, "cookie": cookie, "line": self.line, "url": url}
        self.client.calls.append(call)
        answer = self.client.handler(call)
        if isinstance(answer, FakeResponse):
            return answer
        if isinstance(answer, Exception):
            raise answer
        return FakeResponse(200, json.dumps(answer).encode())

    async def close(self):
        return None


class MockUberEats(UberEatsClient):
    def __init__(self, settings, handler):
        super().__init__(settings)
        self.handler = handler
        self.calls: list[dict] = []

    def _new_session(self, proxy):
        return FakeSession(self, proxy)

    async def _resolved(self, line):
        return line

    def rpcs(self) -> list[str]:
        return [c["rpc"] for c in self.calls]


DEFAULT_ANSWERS = {
    "mapsSearchV1": "maps",
    "getDeliveryLocationV1": "delivery_location",
    "getSearchFeedV1": "search_feed",
    "getFeedV1": "stores_feed",
    "getSearchHomeV2": "search_home",
    "getSearchSuggestionsV1": "suggestions",
    "getInStoreSearchV1": "instore_search",
    "getMenuItemV1": "menu_item",
    "getCatalogPresentationV2": "catalog_aisle",
}


def default_handler(overrides: dict | None = None):
    answers = {**DEFAULT_ANSWERS, **(overrides or {})}

    def handler(call):
        if call["rpc"] == "getStoreV1":
            restaurant = fixture("store_restaurant")
            if call["body"]["storeUuid"] == restaurant["data"]["uuid"]:
                return restaurant
            grocery = fixture("store_grocery")
            if call["body"]["storeUuid"] == grocery["data"]["uuid"]:
                return grocery
            return {"status": "failure", "data": {"message": "store not found", "code": "404"}}
        answer = answers[call["rpc"]]
        return fixture(answer) if isinstance(answer, str) else answer(call) if callable(answer) else answer

    return handler


@pytest.fixture
def settings() -> Settings:
    return Settings(_env_file=None, API_KEY="test-key", UBEREATS_CONNECTOR_KEY="connector-key",
                    UBEREATS_PROXY_LINE_GAP=0, UBEREATS_PROXY_MAX_WAIT=0, UBEREATS_WARM_ON_START=False, UBEREATS_HEDGE_AFTER=0)


@pytest.fixture
def make_api(settings):
    """make_api(handler=None, **setting overrides) -> (client, TestClient)."""
    opened = []

    def build(handler=None, **overrides):
        current = settings.model_copy(update=overrides) if overrides else settings
        client = MockUberEats(current, handler or default_handler())
        api = TestClient(create_app(current, client), headers={"X-API-Key": "test-key"})
        api.__enter__()
        opened.append(api)
        return client, api

    yield build
    for api in opened:
        api.__exit__(None, None, None)


RESTAURANT_ID = "e3d15eee-dd97-43f6-9be4-410d6bb83785"
GROCERY_ID = "8cf22c94-c803-5ff9-8d3e-9e9b5815a2cb"
ADDRESS = "Place de la République, Paris"
