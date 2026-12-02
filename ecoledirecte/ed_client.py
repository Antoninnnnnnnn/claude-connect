"""Adapt the upstream client without letting it retry authentication on its own."""

import json
from inspect import unwrap

from ecoledirecte_api.client import EDClient as UpstreamClient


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
