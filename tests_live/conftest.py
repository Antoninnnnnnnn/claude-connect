"""Opt-in contract tests against the running services.

The unit tests in each service pin *our* parsing against fixtures. They cannot
notice that Leboncoin renamed a field or that La Centrale changed its markup:
the parser keeps returning None and the API keeps answering 200 with thinner
data. These canaries close that gap by asserting that a real response still
carries the fields the LLM docs promise.

They need the services up and the real .env, so they are deselected by default:

    pytest tests_live -m live

Set LIVE_BASE_<SERVICE> to point at another host.
"""

import os
from pathlib import Path

import pytest
from dotenv import dotenv_values

WORKSPACE_ROOT = Path(__file__).resolve().parents[1]

SERVICES = {
    "vinted": ("LIVE_BASE_VINTED", "http://127.0.0.1:8091"),
    "leboncoin": ("LIVE_BASE_LEBONCOIN", "http://127.0.0.1:8092"),
    "ecoledirecte": ("LIVE_BASE_ECOLEDIRECTE", "http://127.0.0.1:8093"),
    "lacentrale": ("LIVE_BASE_CENTRALE", "http://127.0.0.1:8094"),
    "youtube": ("LIVE_BASE_YOUTUBE", "http://127.0.0.1:8095"),
    "ubereats": ("LIVE_BASE_UBEREATS", "http://127.0.0.1:8097"),
}


def pytest_configure(config):
    config.addinivalue_line("markers", "live: hits real upstream services (opt-in)")


def pytest_collection_modifyitems(config, items):
    if config.getoption("-m") == "live":
        return
    skip = pytest.mark.skip(reason="live canary: run with `-m live`")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


def _load_env() -> dict[str, str]:
    """Read the shared .env without importing any service package."""
    env_path = WORKSPACE_ROOT / ".env"
    return {key: value for key, value in dotenv_values(env_path).items() if value is not None} if env_path.exists() else {}


@pytest.fixture(scope="session")
def api_key() -> str:
    key = os.environ.get("API_KEY") or _load_env().get("API_KEY")
    if not key:
        pytest.fail("API_KEY not available: configure .env before running live canaries")
    return key


@pytest.fixture(scope="session")
def bases() -> dict[str, str]:
    return {
        name: os.environ.get(env_var, default)
        for name, (env_var, default) in SERVICES.items()
    }


@pytest.fixture(scope="session")
def http():
    try:
        import httpx
    except ImportError:
        pytest.fail("httpx is missing: install requirements-dev.txt before running live canaries")
    with httpx.Client(timeout=90.0, headers={"User-Agent": "claude-connect-contract-tests/1.2"}) as session:
        yield session


@pytest.fixture(scope="session")
def call(http, api_key, bases):
    def _call(service: str, path: str, allow_errors: bool = False, **params):
        """GET an endpoint with the API key.

        An unavailable upstream must fail a live canary instead of producing a
        green run with skipped tests. Use allow_errors for expected error cases.
        """
        response = http.get(
            f"{bases[service]}{path}",
            params=params or None,
            headers={"X-API-Key": api_key},
        )
        if not allow_errors and response.status_code >= 500:
            pytest.fail(f"{service}{path} unavailable: HTTP {response.status_code}")
        return response

    return _call


@pytest.fixture(scope="session")
def ecoledirecte_ready(call):
    # Trigger the lazy login once for this run. If it fails, dependent checks
    # stop here instead of multiplying failed logins on each data endpoint.
    response = call("ecoledirecte", "/ready", allow_errors=True)
    assert response.status_code == 200, f"EcoleDirecte not ready: HTTP {response.status_code}, check /status and /mfa"
    assert response.json() == {"ok": True, "data": {"status": "ready"}}
