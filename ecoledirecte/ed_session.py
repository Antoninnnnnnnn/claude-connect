"""One shared session, bounded requests, explicit MFA and controlled re-login."""

import asyncio
import json
import logging
import os
import re
import tempfile
import time
from urllib.parse import quote

from config import Settings, get_settings
from ecoledirecte_api.exceptions import GTKException, LoginException, QCMException
from ed_client import EDClient, LoginRefused, SessionExpired, UpstreamError

logger = logging.getLogger(__name__)
_CREDENTIAL_FIELDS = re.compile(
    r'("?(?:identifiant|motdepasse|password|x-token|2fa-token|token|cn|cv)"?\s*[:=]\s*")[^"\n]*(")',
    re.IGNORECASE,
)


def scrub_secrets(text: str, *secrets: str) -> str:
    scrubbed = _CREDENTIAL_FIELDS.sub(r"\1[redacted]\2", str(text))
    for secret in secrets:
        if secret:
            for value in {secret, quote(secret, safe=""), quote(secret)}:
                scrubbed = scrubbed.replace(value, "[redacted]")
    return scrubbed


class EDSessionError(RuntimeError):
    pass


class CredentialsMissing(EDSessionError):
    pass


class CredentialsRejected(EDSessionError):
    pass


class AccountUnavailable(EDSessionError):
    pass


class MfaRequired(EDSessionError):
    pass


class LoginInProgress(EDSessionError):
    pass


class LoginBackoff(EDSessionError):
    pass


class EDSessionManager:
    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.qcm_file = self.settings.qcm_file
        self.qcm_json = self._load_qcm()
        self.client: EDClient | None = None
        self.pending_question = None
        self.pending_propositions = None
        self.mfa_event = asyncio.Event()
        self._login_changed = asyncio.Event()
        self._login_timer: asyncio.Timeout | None = None
        self.login_task: asyncio.Task | None = None
        self.eleve_id = None
        self.is_logged_in = False
        self._lock = asyncio.Lock()
        self._request_lock = asyncio.Lock()
        self._consecutive_failures = 0
        self._credential_failures = 0
        self._next_login_allowed = 0.0
        self._last_error: str | None = None
        self._login_error_type = EDSessionError

    def _load_qcm(self) -> dict:
        try:
            data = json.loads(self.qcm_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or any(
                not isinstance(q, str)
                or not isinstance(a, list)
                or len(a) != 1
                or not isinstance(a[0], str)
                for q, a in data.items()
            ):
                raise ValueError(
                    "Expected an object mapping each question to one answer"
                )
            return data
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.error("Cannot load QCM answers: %s", type(exc).__name__)
            return {}

    def _save_qcm(self) -> bool:
        temporary = None
        try:
            self.qcm_file.parent.mkdir(parents=True, exist_ok=True)
            fd, temporary = tempfile.mkstemp(
                prefix=f".{self.qcm_file.name}.", dir=self.qcm_file.parent
            )
            # mkstemp creates mode 0600 before any security answer is written.
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(
                    {q: a for q, a in self.qcm_json.items() if len(a) == 1},
                    stream,
                    ensure_ascii=False,
                )
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.qcm_file)
            return True
        except OSError as exc:
            logger.error("Cannot save QCM answers: %s", type(exc).__name__)
            return False
        finally:
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass

    def status(self) -> dict:
        wait = max(0.0, self._next_login_allowed - time.monotonic())
        return {
            "logged_in": self.is_logged_in,
            "eleve_id": self.eleve_id,
            "mfa_pending": self.pending_question is not None,
            "consecutive_failures": self._consecutive_failures,
            "credential_failures": self._credential_failures,
            "credentials_rejected": self._credential_failures
            >= self.settings.ed_max_credential_failures,
            "retry_in_s": round(wait, 1) if wait else 0,
            "last_error": self._last_error,
        }

    def _record_failure(self, error: str, *, credential: bool) -> None:
        self._consecutive_failures += 1
        if credential:
            self._credential_failures += 1
        self._last_error = scrub_secrets(
            error,
            self.settings.ed_password,
            self.settings.ed_username,
            self.settings.api_key,
        )
        backoff = min(
            self.settings.ed_login_backoff_base
            * (2 ** min(self._consecutive_failures - 1, 30)),
            self.settings.ed_login_backoff_max,
        )
        self._next_login_allowed = time.monotonic() + backoff
        logger.warning(
            "EcoleDirecte login failed (credential=%s): %s; retry in %.0fs",
            credential,
            self._last_error,
            backoff,
        )

    def _record_success(self) -> None:
        self._consecutive_failures = 0
        self._credential_failures = 0
        self._next_login_allowed = 0.0
        self._last_error = None
        self._login_error_type = EDSessionError

    async def _on_new_question(self, updated_qcm) -> None:
        for question, propositions in updated_qcm.items():
            if len(propositions) > 1:
                self.pending_question = question
                self.pending_propositions = propositions
                break
        else:
            raise EDSessionError("EcoleDirecte did not provide a usable QCM question")

        self.mfa_event.clear()
        self._login_changed.set()
        # User thinking time has its own deadline and does not consume the
        # network timeout. An abandoned question cannot strand login forever.
        timer = self._login_timer
        remaining = None
        if timer is not None:
            remaining = max(0.0, timer.when() - asyncio.get_running_loop().time())
            timer.reschedule(None)
        try:
            await asyncio.wait_for(
                self.mfa_event.wait(), timeout=self.settings.ed_mfa_timeout
            )
        except TimeoutError:
            raise EDSessionError(
                "QCM answer timed out; request the data again to start a new login"
            ) from None
        finally:
            if timer is not None and remaining is not None:
                timer.reschedule(asyncio.get_running_loop().time() + remaining)

    async def get_client(self) -> EDClient:
        if not self.settings.ed_username or not self.settings.ed_password:
            raise CredentialsMissing(
                "ED_USERNAME or ED_PASSWORD not set in environment"
            )
        async with self._lock:
            if self.client is not None and self.is_logged_in:
                return self.client
            if self.pending_question:
                raise MfaRequired("A QCM answer is pending")
            if self.login_task is None or self.login_task.done():
                if (
                    self._credential_failures
                    >= self.settings.ed_max_credential_failures
                ):
                    raise CredentialsRejected(
                        "Credentials rejected; verify the credentials and QCM answers, then restart"
                    )
                wait = self._next_login_allowed - time.monotonic()
                if wait > 0:
                    raise LoginBackoff(
                        f"Login backoff active, retry in {wait:.0f}s. Last error: {self._last_error}"
                    )
                await self._close_client()
                # A cancelled/expired question must be offered again next time.
                self.qcm_json = {q: a for q, a in self.qcm_json.items() if len(a) == 1}
                self.client = EDClient(
                    self.settings.ed_username, self.settings.ed_password, self.qcm_json
                )
                self.client.on_new_question(self._on_new_question)
                self._login_error_type = EDSessionError
                self._login_changed.clear()
                self.login_task = asyncio.create_task(self._perform_login())

        try:
            await asyncio.wait_for(
                self._login_changed.wait(), timeout=self.settings.ed_login_timeout
            )
        except TimeoutError:
            raise LoginInProgress(
                "Login in progress, please retry in a few seconds"
            ) from None
        if self.pending_question:
            raise MfaRequired("A QCM answer is pending")
        if not self.is_logged_in or self.client is None:
            raise self._login_error_type(self._last_error or "Login failed")
        return self.client

    async def _perform_login(self) -> None:
        try:
            async with asyncio.timeout(self.settings.ed_login_timeout) as timer:
                self._login_timer = timer
                result = await self.client.login()
            if not isinstance(result, dict) or result.get("code") != 200:
                raise EDSessionError(
                    "EcoleDirecte returned an unexpected login response"
                )
            accounts = (result.get("data") or {}).get("accounts") or []
            self.eleve_id = next(
                (
                    a.get("id")
                    for a in accounts
                    if a.get("typeCompte") == "E" and a.get("id")
                ),
                None,
            )
            if self.eleve_id is None:
                raise AccountUnavailable(
                    "No student account (typeCompte=E) is available on this login"
                )
            self.is_logged_in = True
            self._record_success()
            logger.info("EcoleDirecte login succeeded")
        except LoginRefused as exc:
            self._login_error_type = CredentialsRejected
            self._record_failure(str(exc), credential=True)
        except AccountUnavailable as exc:
            self._login_error_type = AccountUnavailable
            self._record_failure(str(exc), credential=False)
        except TimeoutError:
            self._record_failure("EcoleDirecte login timed out", credential=False)
        except (GTKException, QCMException):
            self._record_failure(
                "EcoleDirecte verification failed; check the QCM or retry after the backoff",
                credential=False,
            )
        except (LoginException, UpstreamError, EDSessionError) as exc:
            self._record_failure(
                scrub_secrets(
                    str(exc), self.settings.ed_username, self.settings.ed_password
                ),
                credential=False,
            )
        except Exception as exc:  # noqa: BLE001 - sanitize external library/network failures
            self._record_failure(
                f"EcoleDirecte login unavailable ({type(exc).__name__})",
                credential=False,
            )
        finally:
            self._login_timer = None
            self.pending_question = None
            self.pending_propositions = None
            if not self.is_logged_in:
                await self._close_client()
            self._login_changed.set()

    async def request(self, method: str, **params) -> dict:
        """Serialize token use and refresh an expired session at most once."""
        try:
            # The budget includes queueing and a possible session refresh, so a
            # burst of requests cannot keep callers waiting indefinitely.
            async with asyncio.timeout(self.settings.ed_request_timeout):
                async with self._request_lock:
                    return await self._request_locked(method, **params)
        except TimeoutError:
            raise EDSessionError("EcoleDirecte request timed out") from None

    async def _request_locked(self, method: str, **params) -> dict:
        for attempt in range(2):
            client = await self.get_client()
            try:
                result = await getattr(client, method)(
                    eleve_id=str(self.eleve_id), **params
                )
                if not isinstance(result, dict):
                    raise UpstreamError("EcoleDirecte returned an invalid response")
                if result.get("code") == 210:
                    return {**result, "data": None}
                return result
            except SessionExpired:
                await self._close_client()
                if attempt:
                    self._record_failure(
                        "EcoleDirecte rejected the refreshed session", credential=False
                    )
                    raise EDSessionError(self._last_error) from None
            except UpstreamError as exc:
                raise EDSessionError(str(exc)) from None
            except Exception as exc:  # noqa: BLE001 - sanitize external library/network failures
                raise EDSessionError(
                    f"EcoleDirecte request unavailable ({type(exc).__name__})"
                ) from None
        raise EDSessionError("EcoleDirecte request failed")

    def get_pending_mfa(self) -> dict | None:
        if self.pending_question:
            return {
                "question": self.pending_question,
                "propositions": self.pending_propositions,
            }
        return None

    def submit_mfa(self, answer: str) -> tuple[bool, str]:
        if not self.pending_question:
            return False, "No pending MFA question"
        if answer not in (self.pending_propositions or []):
            return False, "Answer must be one of the proposed choices"
        question = self.pending_question
        previous = self.qcm_json.get(question)
        self.qcm_json[question] = [answer]
        if not self._save_qcm():
            if previous is None:
                self.qcm_json.pop(question, None)
            else:
                self.qcm_json[question] = previous
            return False, "Cannot persist the QCM answer; check ED_QCM_FILE permissions"
        self.pending_question = None
        self.pending_propositions = None
        self._record_success()
        self._login_changed.clear()
        self.mfa_event.set()
        return True, "MFA answer submitted, login resuming"

    async def _close_client(self) -> None:
        client = self.client
        self.client = None
        self.is_logged_in = False
        self.eleve_id = None
        if client is not None:
            try:
                await client.close()
            except Exception as exc:  # noqa: BLE001 - best-effort external client cleanup
                logger.debug(
                    "Cannot close EcoleDirecte client (%s)", type(exc).__name__
                )

    async def close(self) -> None:
        task = self.login_task
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        self.login_task = None
        self.pending_question = None
        self.pending_propositions = None
        await self._close_client()


session_manager = EDSessionManager()
