"""Check the running API, respecting its shared login, QCM and backoff.

Usage: venv/bin/python test_login.py [--base-url https://your-api.example]
Print only diagnostic metadata; never credentials, tokens or school data.
"""

import argparse
import json
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from config import get_settings


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8093")
    args = parser.parse_args()
    url = urlsplit(args.base_url)
    if url.scheme != "https" and not (
        url.scheme == "http" and url.hostname in {"127.0.0.1", "localhost", "::1"}
    ):
        parser.error("Use HTTPS, or HTTP on localhost")
    settings = get_settings()
    if not settings.api_key:
        print("API_KEY is missing", file=sys.stderr)
        return 1
    opener = build_opener(NoRedirect)
    request = Request(
        args.base_url.rstrip("/") + "/ready",
        headers={
            "X-API-Key": settings.api_key,
            "Accept": "application/json",
            "User-Agent": "claude-connect-diagnostic/1.2",
        },
    )
    try:
        with opener.open(request, timeout=65) as response:
            body = json.load(response)
            print(
                json.dumps(
                    {
                        "http": response.status,
                        "ok": body.get("ok"),
                        "status": (body.get("data") or {}).get("status"),
                    }
                )
            )
            return 0 if body.get("ok") is True else 1
    except HTTPError as exc:
        try:
            body = json.load(exc)
        except (ValueError, UnicodeError):
            body = {}
        # Remote HTML and full upstream errors are deliberately not printed.
        print(
            json.dumps(
                {
                    "http": exc.code,
                    "ok": False,
                    "code": body.get("code")
                    or (
                        "MFA_REQUIRED"
                        if body.get("error") == "MFA_REQUIRED"
                        else "UNAVAILABLE"
                    ),
                    "retry_after_s": exc.headers.get("Retry-After"),
                }
            )
        )
        return 1
    except (URLError, TimeoutError, ValueError):
        print("API unreachable or invalid response", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
