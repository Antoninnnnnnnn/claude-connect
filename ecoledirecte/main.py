import asyncio
import base64
import logging
import math
import secrets
from contextlib import asynccontextmanager
from datetime import date as Date
from datetime import datetime, timedelta
from html.parser import HTMLParser
from typing import Annotated, Any
from zoneinfo import ZoneInfo

from config import Settings, get_settings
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
from fastapi.responses import JSONResponse
from fastapi.security import APIKeyHeader
from grade_data import format_grades
from starlette.exceptions import HTTPException as StarletteHTTPException

logger = logging.getLogger(__name__)
settings = get_settings()
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if not settings.api_key:
        raise RuntimeError("API_KEY is not configured")
    if not settings.ed_username or not settings.ed_password:
        # Not fatal: the service still answers /health and reports the problem.
        logger.warning(
            "ED_USERNAME / ED_PASSWORD are not set; every data endpoint will fail"
        )
    try:
        yield
    finally:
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


@app.get("/", dependencies=[Depends(reject_unknown_query_parameters)])
async def root() -> dict[str, Any]:
    return {"ok": True, "message": "Ecole Directe API is running."}


@app.get("/health", dependencies=[Depends(reject_unknown_query_parameters)])
async def health() -> dict[str, Any]:
    """Unauthenticated liveness probe: no session detail, it is reachable publicly."""
    return {"ok": True, "data": {"status": "up"}}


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
) -> dict[str, Any]:
    """Récupère l'emploi du temps. Dates au format YYYY-MM-DD."""
    start_date = start_date or datetime.now(ZoneInfo("Europe/Paris")).date()
    end_date = end_date or (start_date + timedelta(days=7))
    if end_date < start_date or (end_date - start_date).days > 31:
        raise HTTPException(
            status_code=422,
            detail="end_date must be on or after start_date, within 31 days",
        )
    raw_data = await call_ed(
        "get_lessons", date_debut=start_date.isoformat(), date_fin=end_date.isoformat()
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


@app.get("/homework", dependencies=protected_dependencies)
async def get_homework(
    with_content: Annotated[
        bool, Query(description="Fetch the assignment text (one extra call per date)")
    ] = True,
    date: Annotated[
        Date | None, Query(description="Retrieve one day, including past dates")
    ] = None,
) -> dict[str, Any]:
    """Récupère les devoirs, avec le texte de chaque devoir."""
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
            day.append(item)
        if day:
            homework[homework_date] = day

    result = {"ok": True, "data": homework}
    if failed_dates:
        result["warnings"] = [
            {"code": "HOMEWORK_CONTENT_UNAVAILABLE", "dates": failed_dates}
        ]
    return result


async def homework_for_date(date: str, *, with_content: bool) -> dict:
    payload = await call_ed("get_homeworks_by_date", date=date)
    entries = []
    for subject in objects(payload_data(payload, dict).get("matieres")):
        to_do = subject.get("aFaire")
        if not isinstance(to_do, dict) or to_do.get("idDevoir") is None:
            continue
        item = {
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
) -> dict[str, Any]:
    """Récupère les notes. Sans année, utilise l'année scolaire en cours."""
    annee_scolaire = annee_scolaire or current_school_year()
    validate_school_year(annee_scolaire)
    raw_data = await call_ed("get_grades_evaluations", annee_scolaire=annee_scolaire)

    data = payload_data(raw_data, dict)
    try:
        return {"ok": True, "data": format_grades(data, annee_scolaire)}
    except (ValueError, TypeError):
        raise HTTPException(
            status_code=502, detail="EcoleDirecte returned an unexpected grades format"
        ) from None


@app.get("/messages", dependencies=protected_dependencies)
async def get_messages(
    annee_scolaire: Annotated[str | None, Query(pattern=r"^\d{4}-\d{4}$")] = None,
) -> dict[str, Any]:
    """Récupère la messagerie (messages reçus)."""
    annee_scolaire = annee_scolaire or current_school_year()
    validate_school_year(annee_scolaire)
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
) -> dict[str, Any]:
    """Open a received message. EcoleDirecte may mark it as read."""
    year = annee_scolaire or current_school_year()
    validate_school_year(year)
    payload = await call_ed("get_message", message_id=message_id, annee_scolaire=year)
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
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host=settings.host, port=settings.port)
