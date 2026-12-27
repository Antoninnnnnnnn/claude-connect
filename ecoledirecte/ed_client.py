"""Adapt the upstream client without letting it retry authentication on its own."""

import copy
import json
import threading
import time
from collections import OrderedDict
from inspect import unwrap
from typing import Any

from ecoledirecte_api.client import EDClient as UpstreamClient


class ResponseTTLCache:
    """Thread-safe in-memory TTL cache for formatted endpoint responses."""

    def __init__(self, *, max_entries: int = 256, clock=time.monotonic):
        self._lock = threading.Lock()
        self._clock = clock
        self._max_entries = max(1, max_entries)
        self._store: OrderedDict[Any, tuple[float, Any]] = OrderedDict()
        self._hits = 0

    @staticmethod
    def make_key(endpoint: str, params: dict[str, Any] | None = None) -> tuple:
        normalized = tuple(
            sorted(
                (
                    str(k),
                    None
                    if v is None
                    else v.isoformat()
                    if hasattr(v, "isoformat")
                    else v,
                )
                for k, v in (params or {}).items()
            )
        )
        return (endpoint, normalized)

    def _prune_locked(self, now: float) -> None:
        expired = [
            key for key, (expires_at, _) in self._store.items() if expires_at <= now
        ]
        for key in expired:
            del self._store[key]

    def get(self, key: Any, *, ttl: float) -> tuple[bool, Any]:
        if ttl <= 0:
            return False, None
        now = self._clock()
        with self._lock:
            entry = self._store.get(key)
            if entry is None:
                return False, None
            expires_at, value = entry
            if expires_at <= now:
                del self._store[key]
                return False, None
            self._store.move_to_end(key)
            self._hits += 1
            return True, copy.deepcopy(value)

    def set(self, key: Any, value: Any, *, ttl: float) -> None:
        if ttl <= 0:
            return
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            self._store[key] = (now + ttl, copy.deepcopy(value))
            self._store.move_to_end(key)
            while len(self._store) > self._max_entries:
                self._store.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._hits = 0

    def stats(self, *, ttl: float) -> dict[str, Any]:
        now = self._clock()
        with self._lock:
            self._prune_locked(now)
            return {
                "entries": len(self._store),
                "hits": self._hits,
                "ttl_s": ttl,
            }


class UpstreamError(RuntimeError):
    """A safe error: contains neither a request payload nor a session token."""

    def __init__(self, message: str, *, code: int | None = None):
        super().__init__(message)
        self.code = code


class LoginRefused(UpstreamError):
    pass


class SessionExpired(UpstreamError):
    pass


class EDClient(UpstreamClient):
    # The library retries *logins* even on a network disconnection. All calls in
    # this service instead share the session manager's lock, timeout and backoff.
    # backoff exposes the original functions through functools.wraps.
    get_lessons = unwrap(UpstreamClient.get_lessons)
    get_homeworks = unwrap(UpstreamClient.get_homeworks)
    get_homeworks_by_date = unwrap(UpstreamClient.get_homeworks_by_date)
    get_grades_evaluations = unwrap(UpstreamClient.get_grades_evaluations)
    get_messages = unwrap(UpstreamClient.get_messages)

    async def get_message(self, eleve_id: str, message_id: int, annee_scolaire: str):
        """Open one received message, as in the upstream inbox interface.

        EcoleDirecte may mark the message as read when this route is opened.
        """
        async with self._require_session().post(
            f"{self.server_endpoint}/eleves/{eleve_id}/messages/{message_id}.awp",
            params={"verbe": "get", "mode": "destinataire", "v": self.api_version},
            data={"data": json.dumps({"anneeMessages": annee_scolaire})},
        ) as response:
            await self.check_response(response, "/messages/detail")
            return await response.json(content_type=None)

    async def download_file(
        self, eleve_id: str, file_id: str | int, file_type: str = "PIECE_JOINTE"
    ) -> dict:
        """Download an attachment via telechargement.awp."""
        async with self._require_session().post(
            f"{self.server_endpoint}/telechargement.awp",
            params={
                "verbe": "get",
                "v": self.api_version,
                "fichierId": str(file_id),
                "leTypeDeFichier": file_type,
            },
            data={"data": json.dumps({"forceDownload": 0, "idEtab": 0})},
        ) as response:
            headers = getattr(response, "headers", None) or {}
            content_type = str(headers.get("Content-Type") or "")
            body = await response.read()
            if "application/json" in content_type.lower() or body.lstrip().startswith(
                b"{"
            ):
                try:
                    parsed = json.loads(body.decode("utf-8"))
                except (ValueError, UnicodeError):
                    parsed = None
                if isinstance(parsed, dict) and "code" in parsed:
                    code = parsed.get("code")
                    if code in (250, 505, 520, 525):
                        raise SessionExpired(
                            "EcoleDirecte session expired or requires authentication",
                            code=code,
                        )
                    if code == 404:
                        return {"code": 404, "data": None}
                    if code != 200:
                        raise UpstreamError(
                            f"EcoleDirecte returned error code {code}", code=code
                        )
            if response.status == 404:
                return {"code": 404, "data": None}
            if response.status >= 400:
                raise UpstreamError(
                    f"EcoleDirecte returned HTTP {response.status}",
                    code=response.status,
                )
            return {
                "code": 200,
                "data": {
                    "content": body,
                    "content_type": content_type or "application/octet-stream",
                    "content_disposition": headers.get("Content-Disposition"),
                },
            }

    @staticmethod
    async def check_response(
        response, path, params=None, payload=None, bypassMFA=False
    ):
        try:
            result = await response.json(content_type=None)
        except (ValueError, UnicodeError) as exc:
            raise UpstreamError(
                f"EcoleDirecte returned a non-JSON response (HTTP {response.status})"
            ) from exc
        if not isinstance(result, dict):
            raise UpstreamError("EcoleDirecte returned an invalid response")
        code = result.get("code")
        if response.status >= 400:
            raise UpstreamError(
                f"EcoleDirecte returned HTTP {response.status}", code=code
            )
        if code in (200, 210) or (code == 250 and bypassMFA):
            return
        if code == 505 and bypassMFA:
            raise LoginRefused(
                "EcoleDirecte refused the login; verify ED_USERNAME and ED_PASSWORD",
                code=code,
            )
        if code in (250, 505, 520, 525):
            raise SessionExpired(
                "EcoleDirecte session expired or requires authentication", code=code
            )
        if code == 517:
            raise UpstreamError(
                "EcoleDirecte API version is no longer supported; update the client",
                code=code,
            )
        raise UpstreamError(f"EcoleDirecte returned error code {code}", code=code)

    async def __post_qcm_connexion__(self, proposition):
        result = await super().__post_qcm_connexion__(proposition)
        # A wrong known answer otherwise loops forever in upstream login().
        if not result or not result.get("cn") or not result.get("cv"):
            raise LoginRefused(
                "EcoleDirecte refused a saved QCM answer; verify the security answers"
            )
        return result
