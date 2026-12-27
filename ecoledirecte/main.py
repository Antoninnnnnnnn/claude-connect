import asyncio
import base64
import logging
import math
import mimetypes
import re
import secrets
from contextlib import asynccontextmanager
from datetime import date as Date
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from config import Settings, get_settings
from ed_client import ResponseTTLCache
from ed_session import (
    AccountUnavailable,
    CredentialsMissing,
    CredentialsRejected,
    EDSessionError,
    LoginBackoff,
    LoginInProgress,
    MfaRequired,
    session_manager,
)
from fastapi import Body, Depends, FastAPI, HTTPException, Path, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import APIKeyHeader
from grade_data import format_grades
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)
settings = get_settings()
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)
response_cache = ResponseTTLCache()


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not settings.api_key:
        raise RuntimeError("API_KEY is not configured")
    if not settings.ed_username or not settings.ed_password:
        # Not fatal: the service still answers /health and reports the problem.
        logger.warning(
            "ED_USERNAME / ED_PASSWORD are not set; every data endpoint will fail"
        )
    response_cache.clear()
    try:
        yield
    finally:
        response_cache.clear()
        await session_manager.close()


app = FastAPI(
    title="Ecole Directe API",
    description="Mini-API REST pour récupérer les données d'École Directe.",
    version="1.3.2",
    docs_url="/docs",
    lifespan=lifespan,
)


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(_: Request, exc: StarletteHTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, dict):
        # Structured details (the MFA payload) are merged, not stringified.
        return JSONResponse(
            status_code=exc.status_code,
            content={"ok": False, **detail},
            headers=exc.headers,
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"ok": False, "error": str(detail)},
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    # Do not echo rejected input: the MFA body can contain a security answer.
    errors = [{k: item[k] for k in ("loc", "msg", "type")} for item in exc.errors()]
    return JSONResponse(
        status_code=422,
        content={"ok": False, "error": "Invalid request parameters", "details": errors},
    )


@app.exception_handler(Exception)
async def generic_error_handler(_: Request, exc: Exception) -> JSONResponse:
    logger.error("Unhandled request error (%s)", type(exc).__name__)
    return JSONResponse(
        status_code=500, content={"ok": False, "error": "Internal server error"}
    )


def verify_api_key(
    x_api_key: Annotated[str | None, Depends(api_key_header)],
    current_settings: Annotated[Settings, Depends(get_settings)],
) -> None:
    if not current_settings.api_key:
        raise HTTPException(
            status_code=500, detail="API_KEY is not configured on server"
        )
    if not x_api_key or not secrets.compare_digest(
        x_api_key.encode(), current_settings.api_key.encode()
    ):
        raise HTTPException(status_code=401, detail="Invalid API Key")


def reject_unknown_query_parameters(request: Request) -> None:
    """Reject invented filters using the parameters declared by the route."""
    pending = [request.scope["route"].dependant]
    allowed = set()
    while pending:
        dependency = pending.pop()
        allowed.update(field.alias for field in dependency.query_params)
        pending.extend(dependency.dependencies)
    unknown = set(request.query_params) - allowed
    if unknown:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "Unknown query parameters",
                "details": [
                    {
                        "loc": ["query", name],
                        "msg": "Unknown parameter",
                        "type": "extra_forbidden",
                    }
                    for name in sorted(unknown)
                ],
            },
        )


protected_dependencies = [
    Depends(verify_api_key),
    Depends(reject_unknown_query_parameters),
]


@app.middleware("http")
async def prevent_sensitive_response_caching(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


async def call_ed(method: str, **params) -> dict:
    """Run a bounded request and expose safe, actionable session errors."""
    try:
        return await session_manager.request(method, **params)
    except MfaRequired:
        raise HTTPException(
            status_code=401,
            detail={
                "error": "MFA_REQUIRED",
                "message": "Veuillez répondre au QCM via l'endpoint POST /mfa",
                "mfa_data": session_manager.get_pending_mfa(),
            },
        ) from None
    except LoginInProgress as exc:
        raise HTTPException(
            status_code=503,
            detail={"error": str(exc), "code": "LOGIN_IN_PROGRESS"},
            headers={"Retry-After": "2"},
        ) from None
    except LoginBackoff as exc:
        wait = max(1, math.ceil(session_manager.status()["retry_in_s"]))
        raise HTTPException(
            status_code=503,
            detail={"error": str(exc), "code": "LOGIN_BACKOFF", "retry_after_s": wait},
            headers={"Retry-After": str(wait)},
        ) from None
    except CredentialsRejected as exc:
        raise HTTPException(
            status_code=502,
            detail={
                "error": str(exc),
                "code": "LOGIN_REFUSED",
                "hint": "Vérifier les identifiants et les éventuels e-mails de validation d'IP ÉcoleDirecte.",
            },
        ) from None
    except AccountUnavailable as exc:
        raise HTTPException(
            status_code=502,
            detail={"error": str(exc), "code": "STUDENT_ACCOUNT_MISSING"},
        ) from None
    except CredentialsMissing as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from None
    except EDSessionError as exc:
        raise HTTPException(
            status_code=502, detail=f"Failed to get client: {exc}"
        ) from None


def current_school_year() -> str:
    now = datetime.now(ZoneInfo("Europe/Paris"))
    year = now.year if now.month >= 8 else now.year - 1
    return f"{year}-{year + 1}"


def validate_school_year(value: str) -> None:
    first, last = map(int, value.split("-"))
    if last != first + 1:
        raise HTTPException(
            status_code=422, detail="annee_scolaire must contain two consecutive years"
        )


def payload_data(payload: dict, expected: type) -> Any:
    value = payload.get("data")
    if value is None:
        return expected()
    if not isinstance(value, expected):
        raise HTTPException(
            status_code=502, detail="EcoleDirecte returned an unexpected data format"
        )
    return value


def objects(value: Any) -> list[dict]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise HTTPException(
            status_code=502, detail="EcoleDirecte returned an unexpected list format"
        )
    return value


def decode_content(value: Any) -> str | None:
    """Decode a base64 EcoleDirecte rich-text field, or return it as-is."""
    if not value:
        return None
    try:
        decoded = base64.b64decode(value, validate=True).decode("utf-8")
    except Exception:  # noqa: BLE001 - upstream sometimes sends plain text
        decoded = str(value)
    return html_to_text(decoded)


class _TextParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in {"script", "style"}:
            self.hidden += 1
        elif not self.hidden:
            if tag in {"br", "p", "div", "li"}:
                self.parts.append("\n")
            if tag == "li":
                self.parts.append("- ")

    def handle_endtag(self, tag):
        if tag in {"script", "style"}:
            self.hidden = max(0, self.hidden - 1)
        elif not self.hidden and tag in {"p", "div", "li"}:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def html_to_text(value: str) -> str:
    """Preserve mathematical < and > signs while removing HTML markup."""
    parser = _TextParser()
    parser.feed(value)
    parser.close()
    text = "".join(parser.parts).replace("\xa0", " ")
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


async def _cached_fetch(
    endpoint: str,
    params: dict[str, Any],
    *,
    fresh: bool,
    loader,
    should_cache=None,
) -> dict[str, Any]:
    ttl = settings.cache_ttl
    key = response_cache.make_key(endpoint, params)
    if not fresh:
        hit, cached = response_cache.get(key, ttl=ttl)
        if hit:
            return cached
    result = await loader()
    if should_cache is None or should_cache(result):
        response_cache.set(key, result, ttl=ttl)
    return result


def format_attachments(
    raw_files: Any, *, default_type: str | None = None
) -> list[dict[str, Any]]:
    if not isinstance(raw_files, list):
        return []
    attachments: list[dict[str, Any]] = []
    for entry in raw_files:
        if not isinstance(entry, dict):
            continue
        item: dict[str, Any] = {
            "id": entry.get("id"),
            "name": entry.get("libelle") or entry.get("name") or entry.get("nom") or None,
            "type": entry.get("type") or default_type,
        }
        size = entry.get("taille") if entry.get("taille") is not None else entry.get("size")
        if size is not None:
            item["size"] = size
        attachments.append(item)
    return attachments


def _safe_filename(name: str | None, fallback: str) -> str:
    cleaned = re.sub(r'[\r\n"/\\]+', "_", (name or "").strip())
    return cleaned or fallback


@app.get("/", dependencies=[Depends(reject_unknown_query_parameters)])
async def root() -> dict[str, Any]:
    return {"ok": True, "message": "Ecole Directe API is running."}


@app.get("/health", dependencies=[Depends(reject_unknown_query_parameters)])
async def health() -> dict[str, Any]:
    """Unauthenticated liveness probe: no session detail, it is reachable publicly."""
    return {
        "ok": True,
        "data": {
            "status": "up",
            "cache": response_cache.stats(ttl=settings.cache_ttl),
        },
    }


@app.get("/status", dependencies=protected_dependencies)
async def status() -> dict[str, Any]:
    """Login state, failure counters and backoff. Behind the API key."""
    return {"ok": True, "data": {"status": "up", "session": session_manager.status()}}


@app.get("/ready", dependencies=protected_dependencies)
async def readiness() -> dict[str, Any]:
    """Unlike /health, verify that the upstream really accepts this session."""
    await call_ed("get_homeworks")
    return {"ok": True, "data": {"status": "ready"}}


@app.get("/mfa", dependencies=protected_dependencies)
async def get_mfa_status() -> dict[str, Any]:
    """Affiche la question QCM en attente s'il y en a une."""
    mfa_data = session_manager.get_pending_mfa()
    if mfa_data:
        return {"ok": False, "mfa_required": True, "data": mfa_data}
    return {"ok": True, "mfa_required": False, "message": "No pending MFA question."}


@app.post("/mfa", dependencies=protected_dependencies)
async def submit_mfa_answer(answer: Annotated[str, Body(embed=True)]) -> dict[str, Any]:
    """Soumet la réponse au QCM en attente."""
    success, message = session_manager.submit_mfa(answer)
    if not success:
        raise HTTPException(status_code=409, detail=message)
    return {"ok": True, "message": message}


@app.get("/schedule", dependencies=protected_dependencies)
async def get_schedule(
    start_date: Annotated[Date | None, Query()] = None,
    end_date: Annotated[Date | None, Query()] = None,
    compact: Annotated[
        bool, Query(description="Omit display metadata and homework flags")
    ] = False,
    fresh: Annotated[
        bool, Query(description="Bypass the short-lived response cache")
    ] = False,
) -> dict[str, Any]:
    """Récupère l'emploi du temps. Dates au format YYYY-MM-DD."""
    start_date = start_date or datetime.now(ZoneInfo("Europe/Paris")).date()
    end_date = end_date or (start_date + timedelta(days=7))
    if end_date < start_date or (end_date - start_date).days > 31:
        raise HTTPException(
            status_code=422,
            detail="end_date must be on or after start_date, within 31 days",
        )

    async def load() -> dict[str, Any]:
        raw_data = await call_ed(
            "get_lessons",
            date_debut=start_date.isoformat(),
            date_fin=end_date.isoformat(),
        )

        lessons = []
        for lesson in objects(payload_data(raw_data, list)):
            # On a COURS the label lives in "matiere"; on an EVENEMENT (outing, meeting,
            # exam slot) it only lives in "text", so fall back before deciding it is empty.
            subject = (lesson.get("matiere") or lesson.get("text") or "").strip()
            if not subject:
                continue
            lessons.append(
                {
                    # Per-occurrence id, stable across calls: use it as the upsert key
                    # when syncing to an external calendar so re-runs don't duplicate.
                    "id": lesson.get("id"),
                    "start": lesson.get("start_date"),
                    "end": lesson.get("end_date"),
                    "subject": subject,
                    "subject_code": lesson.get("codeMatiere") or None,
                    "type": lesson.get("typeCours"),
                    "prof": lesson.get("prof"),
                    "room": lesson.get("salle"),
                    # Empty when the whole class attends, set for half-class / option groups.
                    "group": lesson.get("groupeCode") or None,
                    "color": lesson.get("color") or None,
                    "has_homework": lesson.get("devoirAFaire", False),
                    "has_content": lesson.get("contenuDeSeance", False),
                    "is_cancelled": lesson.get("isAnnule", False),
                    "is_modified": lesson.get("isModifie", False),
                    # Scheduled DS slots need not appear in the homework index.
                    "is_test": lesson.get("codeMatiere") == "DS",
                }
            )
        lessons.sort(key=lambda item: (item["start"] or "", item["end"] or ""))
        if compact:
            omitted = {"color", "subject_code", "has_homework", "has_content"}
            lessons = [
                {key: value for key, value in lesson.items() if key not in omitted}
                for lesson in lessons
            ]
        return {"ok": True, "data": lessons}

    return await _cached_fetch(
        "/schedule",
        {
            "start_date": start_date.isoformat(),
            "end_date": end_date.isoformat(),
            "compact": compact,
        },
        fresh=fresh,
        loader=load,
    )


@app.get("/homework", dependencies=protected_dependencies)
async def get_homework(
    with_content: Annotated[
        bool, Query(description="Fetch the assignment text (one extra call per date)")
    ] = True,
    date: Annotated[
        Date | None, Query(description="Retrieve one day, including past dates")
    ] = None,
    fresh: Annotated[
        bool, Query(description="Bypass the short-lived response cache")
    ] = False,
) -> dict[str, Any]:
    """Récupère les devoirs, avec le texte de chaque devoir."""
    async def load() -> dict[str, Any]:
        if date is not None:
            return await homework_for_date(date.isoformat(), with_content=with_content)
        payload = await call_ed("get_homeworks")

        index = payload_data(payload, dict)
        # The index only flags that an assignment exists ("aFaire": true); the text lives
        # in the per-day endpoint, so fetch each day and key the results by idDevoir.
        contents: dict[int, dict[str, Any]] = {}
        if with_content and index:
            contents, failed_dates = await fetch_homework_contents(sorted(index))
        else:
            failed_dates = []

        homework: dict[str, Any] = {}
        for homework_date, entries in sorted(index.items()):
            day: list[dict[str, Any]] = []
            for entry in objects(entries):
                detail = contents.get(entry.get("idDevoir")) or {}
                item: dict[str, Any] = {
                    "id": entry.get("idDevoir"),
                    "subject": entry.get("matiere"),
                    "subject_code": entry.get("codeMatiere") or None,
                    "done": bool(entry.get("effectue", False)),
                    # EcoleDirecte's flag for "this one is a graded test", not just homework.
                    "is_test": bool(entry.get("interrogation", False)),
                    "given_on": entry.get("donneLe"),
                }
                if detail.get("prof"):
                    item["prof"] = detail["prof"]
                if detail.get("content"):
                    item["content"] = detail["content"]
                attachments = detail.get("attachments") or format_attachments(
                    entry.get("documents"), default_type="FICHIER_CDT"
                )
                if attachments:
                    item["attachments"] = attachments
                day.append(item)
            if day:
                homework[homework_date] = day

        result = {"ok": True, "data": homework}
        if failed_dates:
            result["warnings"] = [
                {"code": "HOMEWORK_CONTENT_UNAVAILABLE", "dates": failed_dates}
            ]
        return result

    return await _cached_fetch(
        "/homework",
        {"with_content": with_content, "date": date.isoformat() if date else None},
        fresh=fresh,
        loader=load,
        should_cache=lambda res: not res.get("warnings"),
    )


async def homework_for_date(date: str, *, with_content: bool) -> dict:
    payload = await call_ed("get_homeworks_by_date", date=date)
    entries = []
    for subject in objects(payload_data(payload, dict).get("matieres")):
        to_do = subject.get("aFaire")
        if not isinstance(to_do, dict) or to_do.get("idDevoir") is None:
            continue
        item: dict[str, Any] = {
            "id": to_do["idDevoir"],
            "subject": subject.get("matiere"),
            "subject_code": subject.get("codeMatiere") or None,
            "done": bool(to_do.get("effectue", False)),
            "is_test": bool(subject.get("interrogation", False)),
            "given_on": to_do.get("donneLe"),
        }
        if subject.get("nomProf"):
            item["prof"] = subject["nomProf"]
        if with_content:
            content = decode_content(to_do.get("contenu"))
            if content:
                item["content"] = content
        attachments = format_attachments(
            to_do.get("documents"), default_type="FICHIER_CDT"
        )
        if attachments:
            item["attachments"] = attachments
        entries.append(item)
    return {"ok": True, "data": {date: entries} if entries else {}}


async def fetch_homework_contents(
    dates: list[str],
) -> tuple[dict[int, dict[str, Any]], list[str]]:
    """Load the assignment text for each date, capped so we don't hammer EcoleDirecte."""
    semaphore = asyncio.Semaphore(4)
    failed_dates = []
    completed_dates = set()
    merged: dict[int, dict[str, Any]] = {}

    async def load(date: str) -> dict[int, dict[str, Any]]:
        async with semaphore:
            try:
                detail = await call_ed("get_homeworks_by_date", date=date)
            except HTTPException as exc:
                # Auth/MFA/backoff failures must remain actionable at the API.
                if exc.status_code != 502 or (
                    isinstance(exc.detail, dict) and exc.detail.get("code")
                ):
                    raise
                logger.warning("Homework detail unavailable for %s", date)
                failed_dates.append(date)
                completed_dates.add(date)
                return {}
        found: dict[int, dict[str, Any]] = {}
        for subject in objects(payload_data(detail, dict).get("matieres")):
            to_do = subject.get("aFaire")
            if not isinstance(to_do, dict):
                continue
            if to_do.get("idDevoir") is None:
                continue
            found[to_do["idDevoir"]] = {
                "content": decode_content(to_do.get("contenu")),
                "prof": subject.get("nomProf"),
                "attachments": format_attachments(
                    to_do.get("documents"), default_type="FICHIER_CDT"
                ),
            }
        merged.update(found)
        completed_dates.add(date)
        return found

    tasks = [asyncio.create_task(load(date)) for date in dates]
    try:
        async with asyncio.timeout(settings.ed_request_timeout):
            await asyncio.gather(*tasks)
    except TimeoutError:
        failed_dates.extend(date for date in dates if date not in completed_dates)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return merged, sorted(failed_dates)


@app.get("/grades", dependencies=protected_dependencies)
async def get_grades(
    annee_scolaire: Annotated[str | None, Query(pattern=r"^\d{4}-\d{4}$")] = None,
    fresh: Annotated[
        bool, Query(description="Bypass the short-lived response cache")
    ] = False,
) -> dict[str, Any]:
    """Récupère les notes. Sans année, utilise l'année scolaire en cours."""
    annee_scolaire = annee_scolaire or current_school_year()
    validate_school_year(annee_scolaire)

    async def load() -> dict[str, Any]:
        raw_data = await call_ed(
            "get_grades_evaluations", annee_scolaire=annee_scolaire
        )
        data = payload_data(raw_data, dict)
        try:
            return {"ok": True, "data": format_grades(data, annee_scolaire)}
        except (ValueError, TypeError):
            raise HTTPException(
                status_code=502,
                detail="EcoleDirecte returned an unexpected grades format",
            ) from None

    return await _cached_fetch(
        "/grades",
        {"annee_scolaire": annee_scolaire},
        fresh=fresh,
        loader=load,
    )


@app.get("/messages", dependencies=protected_dependencies)
async def get_messages(
    annee_scolaire: Annotated[str | None, Query(pattern=r"^\d{4}-\d{4}$")] = None,
    fresh: Annotated[
        bool, Query(description="Bypass the short-lived response cache")
    ] = False,
) -> dict[str, Any]:
    """Récupère la messagerie (messages reçus)."""
    annee_scolaire = annee_scolaire or current_school_year()
    validate_school_year(annee_scolaire)

    async def load() -> dict[str, Any]:
        raw_data = await call_ed(
            "get_messages", family_id=None, annee_scolaire=annee_scolaire
        )
        data = payload_data(raw_data, dict)
        mailboxes = data.get("messages") or {}
        if not isinstance(mailboxes, dict):
            raise HTTPException(
                status_code=502,
                detail="EcoleDirecte returned an unexpected messages format",
            )
        received = objects(mailboxes.get("received"))
        messages = [message_summary(message) for message in received]
        return {"ok": True, "data": messages}

    return await _cached_fetch(
        "/messages",
        {"annee_scolaire": annee_scolaire},
        fresh=fresh,
        loader=load,
    )


def message_summary(message: dict) -> dict:
    sender = message.get("from") or {}
    if not isinstance(sender, dict):
        raise HTTPException(
            status_code=502, detail="EcoleDirecte returned an unexpected sender format"
        )
    return {
        "id": message.get("id"),
        "date": message.get("date"),
        "subject": message.get("subject"),
        "from": f"{sender.get('prenom', '')} {sender.get('nom', '')}".strip(),
        "read": message.get("read", False),
        "has_files": bool(message.get("files")),
    }


@app.get("/messages/{message_id}", dependencies=protected_dependencies)
async def get_message(
    message_id: Annotated[int, Path(gt=0)],
    annee_scolaire: Annotated[str | None, Query(pattern=r"^\d{4}-\d{4}$")] = None,
    fresh: Annotated[
        bool, Query(description="Bypass the short-lived response cache")
    ] = False,
) -> dict[str, Any]:
    """Open a received message. EcoleDirecte may mark it as read."""
    year = annee_scolaire or current_school_year()
    validate_school_year(year)

    async def load() -> dict[str, Any]:
        payload = await call_ed(
            "get_message", message_id=message_id, annee_scolaire=year
        )
        data = payload_data(payload, dict)
        if not data:
            raise HTTPException(status_code=404, detail="Message not found")
        if "id" not in data or "content" not in data:
            raise HTTPException(
                status_code=502, detail="EcoleDirecte returned an incomplete message"
            )
        if data.get("id") not in (None, message_id, str(message_id)):
            raise HTTPException(
                status_code=502, detail="EcoleDirecte returned an unexpected message"
            )
        return {
            "ok": True,
            "data": {
                **message_summary(data),
                "id": message_id,
                "content": decode_content(data.get("content")),
                "attachments": format_attachments(
                    data.get("files"), default_type="PIECE_JOINTE"
                ),
            },
        }

    return await _cached_fetch(
        "/messages/{message_id}",
        {"message_id": message_id, "annee_scolaire": year},
        fresh=fresh,
        loader=load,
    )


@app.get(
    "/messages/{message_id}/attachments/{attachment_id}",
    dependencies=protected_dependencies,
)
async def download_message_attachment(
    message_id: Annotated[int, Path(gt=0)],
    attachment_id: Annotated[str, Path(min_length=1, max_length=128)],
    annee_scolaire: Annotated[str | None, Query(pattern=r"^\d{4}-\d{4}$")] = None,
    fresh: Annotated[
        bool, Query(description="Bypass the short-lived response cache")
    ] = False,
) -> Response:
    """Download one attachment belonging to a received message."""
    year = annee_scolaire or current_school_year()
    validate_school_year(year)
    message_response = await get_message(
        message_id=message_id, annee_scolaire=year, fresh=fresh
    )
    attachments = message_response["data"].get("attachments") or []
    attachment = next(
        (item for item in attachments if str(item.get("id")) == str(attachment_id)),
        None,
    )
    if attachment is None:
        raise HTTPException(status_code=404, detail="Attachment not found")

    payload = await call_ed(
        "download_file",
        file_id=attachment["id"],
        file_type=attachment.get("type") or "PIECE_JOINTE",
    )
    if payload.get("code") == 404 or payload.get("data") is None:
        raise HTTPException(status_code=404, detail="Attachment not found upstream")
    file_data = payload.get("data")
    if not isinstance(file_data, dict) or not isinstance(
        file_data.get("content"), (bytes, bytearray)
    ):
        raise HTTPException(
            status_code=502,
            detail="EcoleDirecte returned an unexpected attachment response",
        )

    filename = _safe_filename(attachment.get("name"), f"attachment-{attachment_id}")
    media_type = (file_data.get("content_type") or "").split(";", 1)[0].strip()
    if not media_type or media_type == "application/octet-stream":
        guessed, _ = mimetypes.guess_type(filename)
        media_type = guessed or "application/octet-stream"
    return Response(
        content=bytes(file_data["content"]),
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Content-Type-Options": "nosniff",
        },
    )


def _select_latest_period(periods: list[dict[str, Any]], today: Date) -> dict[str, Any] | None:
    if not periods:
        return None
    non_annual = [p for p in periods if p.get("is_annual") is not True]
    candidates = non_annual or periods
    started = []
    for period in candidates:
        start_str = period.get("start_date")
        try:
            start = Date.fromisoformat(start_str) if start_str else None
        except ValueError:
            start = None
        if start is None or start <= today:
            started.append(period)
    return started[-1] if started else candidates[-1]


def _http_error_message(exc: HTTPException) -> str:
    if isinstance(exc.detail, dict):
        return str(exc.detail.get("error") or exc.detail.get("message") or exc.detail)
    return str(exc.detail)


@app.get("/summary", dependencies=protected_dependencies)
async def get_summary(
    days: Annotated[
        int,
        Query(
            ge=1,
            le=14,
            description="Number of upcoming days of homework to include",
        ),
    ] = 7,
    fresh: Annotated[
        bool, Query(description="Bypass the short-lived response cache")
    ] = False,
) -> dict[str, Any]:
    """Briefing du jour/semaine: schedule (today/tomorrow), upcoming homework, recent grades, unread messages."""
    today = datetime.now(ZoneInfo("Europe/Paris")).date()
    tomorrow = today + timedelta(days=1)
    horizon = today + timedelta(days=days)
    year = current_school_year()
    errors: dict[str, str] = {}

    async def run_section(name: str, coro):
        try:
            return await coro
        except HTTPException as exc:
            if (
                exc.status_code == 401
                and isinstance(exc.detail, dict)
                and exc.detail.get("error") == "MFA_REQUIRED"
            ):
                raise
            errors[name] = _http_error_message(exc)
            return None

    schedule_section: dict[str, Any] | None = None
    schedule_resp = await run_section(
        "schedule",
        get_schedule(start_date=today, end_date=tomorrow, compact=False, fresh=fresh),
    )
    if schedule_resp is not None:
        lessons = schedule_resp["data"]
        today_str = today.isoformat()
        tomorrow_str = tomorrow.isoformat()
        schedule_section = {
            "today": {
                "date": today_str,
                "lessons": [
                    item
                    for item in lessons
                    if str(item.get("start") or "").startswith(today_str)
                ],
            },
            "tomorrow": {
                "date": tomorrow_str,
                "lessons": [
                    item
                    for item in lessons
                    if str(item.get("start") or "").startswith(tomorrow_str)
                ],
            },
        }

    homework_section: dict[str, Any] | None = None
    homework_resp = await run_section(
        "homework",
        get_homework(with_content=True, date=None, fresh=fresh),
    )
    if homework_resp is not None:
        today_str = today.isoformat()
        horizon_str = horizon.isoformat()
        filtered: dict[str, list[dict[str, Any]]] = {}
        total_count = 0
        pending_count = 0
        for hw_date, items in sorted(homework_resp["data"].items()):
            if today_str <= hw_date <= horizon_str:
                filtered[hw_date] = items
                total_count += len(items)
                pending_count += sum(1 for item in items if not item.get("done"))
        homework_section = {
            "days": days,
            "from": today_str,
            "to": horizon_str,
            "count": total_count,
            "pending_count": pending_count,
            "items_by_date": filtered,
        }
        if homework_resp.get("warnings"):
            homework_section["warnings"] = homework_resp["warnings"]

    grades_section: dict[str, Any] | None = None
    grades_resp = await run_section(
        "grades",
        get_grades(annee_scolaire=year, fresh=fresh),
    )
    if grades_resp is not None:
        grades_data = grades_resp["data"]
        notes = list(grades_data.get("notes") or [])
        notes.sort(
            key=lambda item: (str(item.get("date") or ""), str(item.get("id") or "")),
            reverse=True,
        )
        grades_section = {
            "annee_scolaire": grades_data.get("annee_scolaire"),
            "recent": notes[:10],
            "latest_period": _select_latest_period(
                grades_data.get("periodes") or [], today
            ),
        }

    messages_section: dict[str, Any] | None = None
    messages_resp = await run_section(
        "messages",
        get_messages(annee_scolaire=year, fresh=fresh),
    )
    if messages_resp is not None:
        all_messages = messages_resp["data"]
        unread = [item for item in all_messages if not item.get("read")]
        messages_section = {
            "total_count": len(all_messages),
            "unread_count": len(unread),
            "unread_preview": unread[:5],
        }

    return {
        "ok": True,
        "data": {
            "date": today.isoformat(),
            "days": days,
            "schedule": schedule_section,
            "homework": homework_section,
            "grades": grades_section,
            "messages": messages_section,
            "errors": errors,
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host=settings.host, port=settings.port)
