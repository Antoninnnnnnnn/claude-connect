import asyncio
import base64
from unittest.mock import AsyncMock

import main
import pytest
from ed_session import (
    CredentialsMissing,
    CredentialsRejected,
    EDSessionError,
    LoginBackoff,
    LoginInProgress,
    MfaRequired,
)
from fastapi.testclient import TestClient


@pytest.fixture
def api(settings, manager, monkeypatch):
    manager.request = AsyncMock(return_value={"code": 200, "data": {}})
    monkeypatch.setattr(main, "settings", settings)
    monkeypatch.setattr(main, "session_manager", manager)
    main.app.dependency_overrides[main.get_settings] = lambda: settings
    try:
        with TestClient(main.app, headers={"X-API-Key": settings.api_key}) as client:
            yield client, manager
    finally:
        main.app.dependency_overrides.clear()


@pytest.mark.parametrize(
    "path",
    [
        "/ready",
        "/status",
        "/mfa",
        "/schedule",
        "/homework",
        "/grades",
        "/messages",
        "/summary",
        "/messages/7/attachments/1",
    ],
)
def test_protected_routes_never_access_upstream_without_a_key(api, path):
    client, manager = api
    assert client.get(path, headers={"X-API-Key": "wrong-key"}).status_code == 401
    manager.request.assert_not_awaited()


def test_health_is_public_and_does_not_start_a_login(api):
    client, manager = api
    response = client.get("/health", headers={"X-API-Key": ""})
    body = response.json()
    assert body["ok"] is True
    assert body["data"]["status"] == "up"
    assert body["data"]["cache"] == {"entries": 0, "hits": 0, "ttl_s": 120.0}
    manager.request.assert_not_awaited()


def test_readiness_actually_checks_upstream(api):
    client, manager = api
    assert client.get("/ready").json() == {"ok": True, "data": {"status": "ready"}}
    manager.request.assert_awaited_once_with("get_homeworks")


@pytest.mark.parametrize(
    "error,status,code",
    [
        (CredentialsMissing("missing"), 500, None),
        (CredentialsRejected("refused"), 502, "LOGIN_REFUSED"),
        (LoginBackoff("wait"), 503, "LOGIN_BACKOFF"),
        (LoginInProgress("running"), 503, "LOGIN_IN_PROGRESS"),
        (EDSessionError("unavailable"), 502, None),
    ],
)
def test_session_errors_remain_actionable(api, error, status, code):
    client, manager = api
    manager.request.side_effect = error
    response = client.get("/ready")
    assert response.status_code == status
    assert response.json()["ok"] is False
    assert response.json().get("code") == code
    if status == 503:
        assert int(response.headers["Retry-After"]) >= 1


def test_mfa_is_relayed_and_only_proposed_answers_are_accepted(api):
    client, manager = api
    manager.pending_question = "A question?"
    manager.pending_propositions = ["yes", "no"]
    manager.request.side_effect = MfaRequired()
    response = client.get("/ready")
    assert response.status_code == 401
    assert response.json()["error"] == "MFA_REQUIRED"
    assert response.json()["mfa_data"]["propositions"] == ["yes", "no"]
    assert client.post("/mfa", json={"answer": "guess"}).status_code == 409
    assert client.post("/mfa", json={"answer": "yes"}).status_code == 200
    assert client.get("/mfa").json()["mfa_required"] is False


def test_validation_does_not_echo_a_security_answer(api):
    client, _ = api
    response = client.post("/mfa", json={"answer": {"private-answer": "value"}})
    assert response.status_code == 422
    assert "private-answer" not in response.text


@pytest.mark.parametrize(
    "query",
    [
        "start_date=2026-02-30",
        "start_date=2026-11-15&end_date=2026-11-14",
        "start_date=2026-01-01&end_date=2026-12-31",
    ],
)
def test_invalid_schedule_ranges_fail_before_login(api, query):
    client, manager = api
    assert client.get("/schedule?" + query).status_code == 422
    manager.request.assert_not_awaited()


def test_schedule_defaults_end_to_a_week_after_the_requested_start(api):
    client, manager = api
    manager.request.return_value = {
        "code": 200,
        "data": [
            {
                "id": 2,
                "text": "Meeting",
                "start_date": "2026-01-02 12:00",
                "end_date": "2026-01-02 13:00",
                "typeCours": "EVENEMENT",
            },
            {
                "id": 1,
                "matiere": "Maths",
                "start_date": "2026-01-01 12:00",
                "end_date": "2026-01-01 13:00",
                "isAnnule": True,
            },
        ],
    }
    data = client.get("/schedule?start_date=2026-01-01").json()["data"]
    manager.request.assert_awaited_once_with(
        "get_lessons", date_debut="2026-01-01", date_fin="2026-01-08"
    )
    assert [item["id"] for item in data] == [1, 2]
    assert data[1]["subject"] == "Meeting"
    assert data[0]["is_cancelled"] is True


@pytest.mark.parametrize("endpoint", ["/grades", "/messages"])
def test_invalid_school_year_fails_before_login(api, endpoint):
    client, manager = api
    assert client.get(endpoint + "?annee_scolaire=2025-2028").status_code == 422
    manager.request.assert_not_awaited()


def test_homework_content_is_decoded_and_joined_by_id(api):
    client, manager = api
    encoded = base64.b64encode(
        "<p>3 &lt; 5 et 7 &gt; 6</p><ul><li>Réviser</li></ul>".encode()
    ).decode()

    async def request(method, **params):
        if method == "get_homeworks":
            return {
                "data": {
                    "2026-11-16": [
                        {"idDevoir": 7, "matiere": "Maths", "interrogation": True}
                    ]
                }
            }
        return {
            "data": {
                "matieres": [
                    {
                        "nomProf": "Teacher",
                        "aFaire": {"idDevoir": 7, "contenu": encoded},
                    }
                ]
            }
        }

    manager.request.side_effect = request
    body = client.get("/homework").json()
    item = body["data"]["2026-11-16"][0]
    assert item["content"] == "3 < 5 et 7 > 6\n- Réviser"
    assert item["is_test"] is True
    assert not body.get("warnings")


def test_homework_without_content_makes_only_one_call(api):
    client, manager = api
    manager.request.return_value = {
        "data": {"2026-11-16": [{"idDevoir": 7, "matiere": "Maths"}]}
    }
    assert client.get("/homework?with_content=false").status_code == 200
    manager.request.assert_awaited_once_with("get_homeworks")


def test_missing_homework_detail_is_explicit_instead_of_silent(api):
    client, manager = api
    manager.request.side_effect = [
        {"data": {"2026-11-16": [{"idDevoir": 7, "matiere": "Maths"}]}},
        EDSessionError("detail unavailable"),
    ]
    response = client.get("/homework")
    assert response.status_code == 200
    assert response.json()["warnings"] == [
        {"code": "HOMEWORK_CONTENT_UNAVAILABLE", "dates": ["2026-11-16"]}
    ]


def test_qcm_during_homework_enrichment_is_not_hidden(api):
    client, manager = api
    manager.request.side_effect = [
        {"data": {"2026-11-16": [{"idDevoir": 7, "matiere": "Maths"}]}},
        MfaRequired(),
    ]
    assert client.get("/homework").json()["error"] == "MFA_REQUIRED"


def test_total_homework_enrichment_has_a_deadline(api):
    client, manager = api

    async def request(method, **params):
        if method == "get_homeworks":
            return {"data": {"2026-11-16": [{"idDevoir": 7, "matiere": "Maths"}]}}
        await asyncio.Event().wait()

    manager.request.side_effect = request
    body = client.get("/homework").json()
    assert body["ok"] is True
    assert body["warnings"][0]["dates"] == ["2026-11-16"]


@pytest.mark.parametrize(
    "endpoint,value",
    [("/schedule", {}), ("/homework", []), ("/grades", []), ("/messages", [])],
)
def test_upstream_schema_changes_return_502_instead_of_empty_success(
    api, endpoint, value
):
    client, manager = api
    manager.request.return_value = {"code": 200, "data": value}
    response = client.get(endpoint)
    assert response.status_code == 502
    assert response.json()["ok"] is False


def test_html_parser_preserves_math_and_omits_scripts():
    assert (
        main.html_to_text("3 < 5 et 7 > 6<br>suite<script>secret()</script>")
        == "3 < 5 et 7 > 6\nsuite"
    )


def test_standard_http_errors_use_the_documented_envelope(api):
    client, _ = api
    response = client.get("/unknown")
    assert response.status_code == 404
    assert response.json() == {"ok": False, "error": "Not Found"}
    response = client.post("/schedule")
    assert response.status_code == 405
    assert response.json()["ok"] is False
    assert response.headers["Allow"] == "GET"


def test_school_data_is_not_cacheable(api):
    client, _ = api
    assert client.get("/homework").headers["Cache-Control"] == "no-store"


def test_openapi_exposes_standard_api_key_auth(api):
    client, _ = api
    schema = client.get("/openapi.json").json()
    assert (
        schema["components"]["securitySchemes"]["APIKeyHeader"]["name"] == "X-API-Key"
    )
    assert schema["paths"]["/ready"]["get"]["security"] == [{"APIKeyHeader": []}]


@pytest.mark.parametrize(
    "path",
    [
        "/",
        "/health",
        "/status",
        "/ready",
        "/mfa",
        "/schedule",
        "/homework",
        "/grades",
        "/messages",
        "/messages/7",
        "/messages/7/attachments/1",
        "/summary",
    ],
)
def test_unknown_query_parameters_are_rejected_before_upstream_access(api, path):
    client, manager = api
    response = client.get(path, params={"invented_filter": "secret-value"})
    assert response.status_code == 422
    assert response.json()["error"] == "Unknown query parameters"
    assert "secret-value" not in response.text
    manager.request.assert_not_awaited()


def test_unknown_query_parameters_do_not_override_authentication(api):
    client, manager = api
    assert (
        client.get("/homework?invented=1", headers={"X-API-Key": "invalid"}).status_code
        == 401
    )
    manager.request.assert_not_awaited()


def test_compact_schedule_preserves_identity_times_and_cancellation(api):
    client, manager = api
    manager.request.return_value = {
        "data": [
            {
                "id": 8,
                "matiere": "Maths",
                "start_date": "2026-11-16 08:00",
                "end_date": "2026-11-16 09:00",
                "isAnnule": True,
                "color": "#abc",
                "codeMatiere": "MAT",
                "groupeCode": "G1",
            }
        ]
    }
    full = client.get("/schedule").json()["data"][0]
    compact = client.get("/schedule?compact=true").json()["data"][0]
    assert "color" in full and "subject_code" in full
    assert not {"color", "subject_code", "has_homework", "has_content"}.intersection(
        compact
    )
    for key in [
        "id",
        "start",
        "end",
        "subject",
        "prof",
        "room",
        "group",
        "is_cancelled",
        "is_modified",
    ]:
        assert compact[key] == full[key]


def test_past_homework_date_uses_the_actual_day_route(api):
    client, manager = api
    manager.request.return_value = {
        "data": {
            "matieres": [
                {
                    "matiere": "Maths",
                    "codeMatiere": "MAT",
                    "interrogation": True,
                    "nomProf": "Teacher",
                    "aFaire": {
                        "idDevoir": 91,
                        "effectue": True,
                        "donneLe": "2026-01-01",
                        "contenu": base64.b64encode(b"Past homework").decode(),
                    },
                }
            ]
        }
    }
    response = client.get("/homework?date=2026-01-02")
    assert response.status_code == 200
    item = response.json()["data"]["2026-01-02"][0]
    assert (
        item["content"] == "Past homework"
        and item["is_test"] is True
        and item["done"] is True
    )
    manager.request.assert_awaited_once_with("get_homeworks_by_date", date="2026-01-02")


def test_dated_homework_without_content_omits_text(api):
    client, manager = api
    manager.request.return_value = {
        "data": {
            "matieres": [
                {"matiere": "Maths", "aFaire": {"idDevoir": 1, "contenu": "Homework"}}
            ]
        }
    }
    response = client.get("/homework?date=2026-01-02&with_content=false")
    assert "content" not in response.json()["data"]["2026-01-02"][0]
    assert manager.request.await_count == 1


def test_invalid_homework_date_does_not_start_login(api):
    client, manager = api
    assert client.get("/homework?date=2026-02-30").status_code == 422
    manager.request.assert_not_awaited()


def test_empty_past_homework_day_is_an_empty_collection(api):
    client, manager = api
    manager.request.return_value = {"data": {"matieres": []}}
    assert client.get("/homework?date=2026-01-02").json() == {"ok": True, "data": {}}


def test_messages_headers_include_id_and_never_bulk_load_contents(api):
    client, manager = api
    manager.request.return_value = {
        "data": {
            "messages": {
                "received": [
                    {
                        "id": 7,
                        "content": "private-body",
                        "subject": "Subject",
                        "from": {"prenom": "A", "nom": "Teacher"},
                    }
                ]
            }
        }
    }
    body = client.get("/messages").json()
    assert body["data"][0]["id"] == 7
    assert "private-body" not in str(body)
    assert manager.request.await_count == 1


def test_message_detail_decodes_body_and_uses_the_supplied_year(api):
    client, manager = api
    manager.request.return_value = {
        "data": {
            "id": 7,
            "content": base64.b64encode("<p>Texte reçu</p>".encode()).decode(),
            "subject": "Subject",
            "read": True,
            "files": [{"id": 1}],
            "from": {"nom": "Teacher"},
        }
    }
    response = client.get("/messages/7?annee_scolaire=2025-2026")
    assert response.status_code == 200
    assert response.json()["data"]["content"] == "Texte reçu"
    assert response.json()["data"]["has_files"] is True
    manager.request.assert_awaited_once_with(
        "get_message", message_id=7, annee_scolaire="2025-2026"
    )


@pytest.mark.parametrize(
    "path",
    [
        "/messages/0",
        "/messages/-1",
        "/messages/not-an-id",
        "/messages/7?annee_scolaire=2025-2028",
    ],
)
def test_invalid_message_identifiers_and_years_do_not_access_upstream(api, path):
    client, manager = api
    assert client.get(path).status_code == 422
    manager.request.assert_not_awaited()


def test_message_not_found_is_not_a_success_with_empty_body(api):
    client, _ = api
    assert client.get("/messages/7").status_code == 404


def test_incomplete_message_payload_is_not_reported_as_an_empty_message(api):
    client, manager = api
    manager.request.return_value = {"data": {"id": 7}}
    assert client.get("/messages/7").status_code == 502


def test_ds_slots_are_tests_even_when_they_have_no_homework(api):
    client, manager = api
    manager.request.return_value = {
        "data": [
            {
                "id": 9,
                "matiere": "DEVOIR SURVEILLE",
                "codeMatiere": "DS",
                "start_date": "2026-11-17 08:00",
                "end_date": "2026-11-17 08:55",
            }
        ]
    }
    for suffix in ["", "?compact=true"]:
        item = client.get("/schedule" + suffix).json()["data"][0]
        assert item["is_test"] is True
        assert item["subject"] == "DEVOIR SURVEILLE"


def test_regular_classes_are_not_labeled_as_scheduled_tests(api):
    client, manager = api
    manager.request.return_value = {
        "data": [{"id": 10, "matiere": "Maths", "codeMatiere": "MATHS"}]
    }
    assert client.get("/schedule").json()["data"][0]["is_test"] is False


def test_message_detail_checks_that_upstream_returned_the_requested_message(api):
    client, manager = api
    manager.request.return_value = {"data": {"id": 8, "content": "Wrong message"}}
    assert client.get("/messages/7").status_code == 502


# ----------------------------------------------------------- TTL cache & fresh


def test_ttl_cache_hits_and_fresh_bypass_and_health_stats(api, monkeypatch):
    client, manager = api
    now = [100.0]
    monkeypatch.setattr(main.response_cache, "_clock", lambda: now[0])

    manager.request.return_value = {
        "data": [
            {
                "id": 1,
                "matiere": "Maths",
                "start_date": "2026-01-01 08:00",
                "end_date": "2026-01-01 09:00",
            }
        ]
    }
    first = client.get("/schedule?start_date=2026-01-01&end_date=2026-01-02").json()
    second = client.get("/schedule?start_date=2026-01-01&end_date=2026-01-02").json()
    assert first == second
    assert manager.request.await_count == 1

    health = client.get("/health", headers={"X-API-Key": ""}).json()["data"]["cache"]
    assert health == {"entries": 1, "hits": 1, "ttl_s": 120.0}

    # fresh=true bypasses cache and updates the cached entry.
    manager.request.return_value = {
        "data": [
            {
                "id": 2,
                "matiere": "Physique",
                "start_date": "2026-01-01 10:00",
                "end_date": "2026-01-01 11:00",
            }
        ]
    }
    refreshed = client.get(
        "/schedule?start_date=2026-01-01&end_date=2026-01-02&fresh=true"
    ).json()
    assert refreshed["data"][0]["subject"] == "Physique"
    assert manager.request.await_count == 2

    # Subsequent non-fresh call sees refreshed value from cache.
    cached_after_refresh = client.get(
        "/schedule?start_date=2026-01-01&end_date=2026-01-02"
    ).json()
    assert cached_after_refresh["data"][0]["subject"] == "Physique"
    assert manager.request.await_count == 2

    # After TTL expires, upstream is called again.
    now[0] += 121.0
    client.get("/schedule?start_date=2026-01-01&end_date=2026-01-02")
    assert manager.request.await_count == 3


def test_ttl_cache_covers_grades_homework_messages_and_message_detail(api):
    client, manager = api

    async def request(method, **params):
        if method == "get_grades_evaluations":
            return {"data": {"periodes": [], "notes": []}}
        if method == "get_homeworks":
            return {"data": {"2026-11-16": [{"idDevoir": 1, "matiere": "Maths"}]}}
        if method == "get_messages":
            return {"data": {"messages": {"received": []}}}
        if method == "get_message":
            return {
                "data": {
                    "id": 7,
                    "content": "hello",
                    "subject": "Hi",
                    "from": {"nom": "Prof"},
                }
            }
        return {"data": {}}

    manager.request.side_effect = request
    year = main.current_school_year()

    assert client.get("/grades").status_code == 200
    assert client.get(f"/grades?annee_scolaire={year}").status_code == 200
    assert client.get("/homework?with_content=false").status_code == 200
    assert client.get("/homework?with_content=false").status_code == 200
    assert client.get("/messages").status_code == 200
    assert client.get("/messages").status_code == 200
    assert client.get("/messages/7").status_code == 200
    assert client.get("/messages/7").status_code == 200
    # 4 distinct endpoints -> only 4 upstream calls despite 8 HTTP requests.
    assert manager.request.await_count == 4

    health = client.get("/health", headers={"X-API-Key": ""}).json()["data"]["cache"]
    assert health["entries"] == 4
    assert health["hits"] == 4


def test_partial_homework_warning_is_not_cached(api):
    client, manager = api
    manager.request.side_effect = [
        {"data": {"2026-11-16": [{"idDevoir": 7, "matiere": "Maths"}]}},
        EDSessionError("detail unavailable"),
        {"data": {"2026-11-16": [{"idDevoir": 7, "matiere": "Maths"}]}},
        {
            "data": {
                "matieres": [
                    {"nomProf": "Prof", "aFaire": {"idDevoir": 7, "contenu": "Ex 1"}}
                ]
            }
        },
    ]
    first = client.get("/homework").json()
    assert first.get("warnings")
    second = client.get("/homework").json()
    assert not second.get("warnings")
    assert second["data"]["2026-11-16"][0]["content"] == "Ex 1"


# -------------------------------------------------------------------- /summary


def test_summary_aggregates_all_sections(api):
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    client, manager = api
    today = datetime.now(ZoneInfo("Europe/Paris")).date()
    tomorrow = today + timedelta(days=1)
    in_3_days = today + timedelta(days=3)
    in_20_days = today + timedelta(days=20)

    async def request(method, **params):
        if method == "get_lessons":
            return {
                "data": [
                    {
                        "id": 1,
                        "matiere": "Maths",
                        "start_date": f"{today.isoformat()} 08:00",
                        "end_date": f"{today.isoformat()} 09:00",
                    },
                    {
                        "id": 2,
                        "matiere": "Histoire",
                        "start_date": f"{tomorrow.isoformat()} 10:00",
                        "end_date": f"{tomorrow.isoformat()} 11:00",
                    },
                ]
            }
        if method == "get_homeworks":
            return {
                "data": {
                    in_3_days.isoformat(): [
                        {"idDevoir": 11, "matiere": "Maths", "effectue": False},
                        {"idDevoir": 12, "matiere": "Français", "effectue": True},
                    ],
                    in_20_days.isoformat(): [
                        {"idDevoir": 13, "matiere": "SVT", "effectue": False}
                    ],
                }
            }
        if method == "get_homeworks_by_date":
            return {
                "data": {
                    "matieres": [
                        {
                            "nomProf": "M. Dupont",
                            "aFaire": {"idDevoir": 11, "contenu": "Ex 4"},
                        }
                    ]
                }
            }
        if method == "get_grades_evaluations":
            return {
                "data": {
                    "parametrage": {
                        "affichageMoyenne": True,
                        "moyenneGenerale": True,
                        "moyenneUniquementPeriodeCloture": False,
                        "moyennePeriodeReleve": True,
                        "moyenneEleve": True,
                        "moyenneEleveDansMoyenne": True,
                        "moyenneClasse": True,
                        "moyenneSur": "20",
                    },
                    "periodes": [
                        {
                            "idPeriode": "A001",
                            "codePeriode": "A001",
                            "periode": "Trimestre 1",
                            "annuel": False,
                            "dateDebut": "2020-09-01",
                            "dateFin": "2020-12-20",
                            "ensembleMatieres": {
                                "moyenneGenerale": "15,5",
                                "moyenneClasse": "13,0",
                                "disciplines": [],
                            },
                        }
                    ],
                    "notes": [
                        {
                            "id": i,
                            "date": f"2026-01-{i:02d}",
                            "libelleMatiere": "Maths",
                            "codeMatiere": "MAT",
                            "codePeriode": "A001",
                            "devoir": f"DS {i}",
                            "valeur": "16",
                            "noteSur": "20",
                            "coef": "1",
                        }
                        for i in range(1, 13)
                    ],
                }
            }
        if method == "get_messages":
            return {
                "data": {
                    "messages": {
                        "received": [
                            {
                                "id": 101,
                                "date": "2026-01-10",
                                "subject": "Urgent",
                                "read": False,
                                "from": {"prenom": "Jean", "nom": "Martin"},
                            },
                            {
                                "id": 102,
                                "date": "2026-01-09",
                                "subject": "Lu",
                                "read": True,
                                "from": {"prenom": "Anne", "nom": "Durand"},
                            },
                        ]
                    }
                }
            }
        return {"data": {}}

    manager.request.side_effect = request
    response = client.get("/summary?days=7")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    data = body["data"]
    assert data["errors"] == {}
    assert data["days"] == 7
    assert [l["subject"] for l in data["schedule"]["today"]["lessons"]] == ["Maths"]
    assert [l["subject"] for l in data["schedule"]["tomorrow"]["lessons"]] == [
        "Histoire"
    ]
    assert in_3_days.isoformat() in data["homework"]["items_by_date"]
    assert in_20_days.isoformat() not in data["homework"]["items_by_date"]
    assert data["homework"]["count"] == 2
    assert data["homework"]["pending_count"] == 1
    assert len(data["grades"]["recent"]) == 10
    assert data["grades"]["recent"][0]["id"] == 12
    assert data["grades"]["latest_period"]["code"] == "A001"
    assert data["messages"]["total_count"] == 2
    assert data["messages"]["unread_count"] == 1
    assert data["messages"]["unread_preview"][0]["subject"] == "Urgent"


def test_summary_handles_partial_section_failures_gracefully(api):
    client, manager = api

    async def request(method, **params):
        if method == "get_lessons":
            return {"data": []}
        if method == "get_homeworks":
            return {"data": {}}
        if method == "get_grades_evaluations":
            raise EDSessionError("grades upstream error")
        if method == "get_messages":
            return {"data": {"messages": {"received": []}}}
        return {"data": {}}

    manager.request.side_effect = request
    response = client.get("/summary")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["schedule"] is not None
    assert data["homework"] is not None
    assert data["messages"] is not None
    assert data["grades"] is None
    assert "grades" in data["errors"]
    assert "grades upstream error" in data["errors"]["grades"]


def test_summary_surfaces_mfa_required_and_validates_days(api):
    client, manager = api
    assert client.get("/summary?days=0").status_code == 422
    assert client.get("/summary?days=15").status_code == 422
    manager.request.assert_not_awaited()

    manager.request.side_effect = MfaRequired()
    response = client.get("/summary")
    assert response.status_code == 401
    assert response.json()["error"] == "MFA_REQUIRED"


# ----------------------------------------------------------------- attachments


def test_message_and_homework_surface_attachment_metadata(api):
    client, manager = api

    async def request(method, **params):
        if method == "get_message":
            return {
                "data": {
                    "id": 7,
                    "content": "Voir PJ",
                    "subject": "Circulaire",
                    "read": True,
                    "from": {"nom": "Vie Scolaire"},
                    "files": [
                        {
                            "id": 501,
                            "libelle": "circulaire.pdf",
                            "type": "PIECE_JOINTE",
                            "taille": 4096,
                        }
                    ],
                }
            }
        if method == "get_homeworks_by_date":
            return {
                "data": {
                    "matieres": [
                        {
                            "matiere": "SVT",
                            "aFaire": {
                                "idDevoir": 21,
                                "contenu": "Lire le document",
                                "documents": [
                                    {
                                        "id": 88,
                                        "libelle": "schema.png",
                                        "taille": 1024,
                                    }
                                ],
                            },
                        }
                    ]
                }
            }
        return {"data": {}}

    manager.request.side_effect = request
    msg = client.get("/messages/7").json()["data"]
    assert msg["has_files"] is True
    assert msg["attachments"] == [
        {
            "id": 501,
            "name": "circulaire.pdf",
            "type": "PIECE_JOINTE",
            "size": 4096,
        }
    ]

    hw = client.get("/homework?date=2026-11-16").json()["data"]["2026-11-16"][0]
    assert hw["attachments"] == [
        {"id": 88, "name": "schema.png", "type": "FICHIER_CDT", "size": 1024}
    ]


def test_download_message_attachment_returns_bytes_and_headers(api):
    client, manager = api

    async def request(method, **params):
        if method == "get_message":
            return {
                "data": {
                    "id": 7,
                    "content": "PJ",
                    "subject": "Doc",
                    "from": {"nom": "Prof"},
                    "files": [
                        {
                            "id": 501,
                            "libelle": "cours.pdf",
                            "type": "PIECE_JOINTE",
                        }
                    ],
                }
            }
        if method == "download_file":
            assert params == {"file_id": 501, "file_type": "PIECE_JOINTE"}
            return {
                "code": 200,
                "data": {
                    "content": b"%PDF-1.4\nhello",
                    "content_type": "application/octet-stream",
                },
            }
        return {"data": {}}

    manager.request.side_effect = request
    response = client.get("/messages/7/attachments/501")
    assert response.status_code == 200
    assert response.content == b"%PDF-1.4\nhello"
    assert response.headers["content-type"] == "application/pdf"
    assert response.headers["content-disposition"] == 'attachment; filename="cours.pdf"'
    assert response.headers["cache-control"] == "no-store"


def test_download_missing_attachment_returns_404_without_downloading(api):
    client, manager = api
    manager.request.return_value = {
        "data": {
            "id": 7,
            "content": "PJ",
            "subject": "Doc",
            "from": {"nom": "Prof"},
            "files": [{"id": 501, "libelle": "cours.pdf"}],
        }
    }
    response = client.get("/messages/7/attachments/999")
    assert response.status_code == 404
    assert manager.request.await_count == 1
