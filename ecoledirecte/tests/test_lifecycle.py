import asyncio
import json
from unittest.mock import AsyncMock, Mock

import ed_session
import pytest
from ed_client import LoginRefused, SessionExpired
from ed_session import (
    AccountUnavailable,
    CredentialsRejected,
    EDSessionError,
    LoginBackoff,
    MfaRequired,
)

SUCCESS = {"code": 200, "data": {"accounts": [{"id": 42, "typeCompte": "E"}]}}


class Client:
    def __init__(self, result=SUCCESS, request_result=None):
        self.login = AsyncMock(return_value=result)
        self.close = AsyncMock()
        self.get_homeworks = AsyncMock(
            return_value=request_result or {"code": 200, "data": {}}
        )
        self.callback = None

    def on_new_question(self, callback):
        self.callback = callback


def install(monkeypatch, *clients):
    instances = iter(clients)
    factory = Mock(side_effect=lambda *args: next(instances))
    monkeypatch.setattr(ed_session, "EDClient", factory)
    return factory


@pytest.mark.anyio
async def test_concurrent_requests_share_one_login_and_one_token_user(
    manager, monkeypatch
):
    client = Client()
    active = peak = 0

    async def request(**params):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.001)
        active -= 1
        assert params["eleve_id"] == "42"
        return {"code": 200, "data": {}}

    client.get_homeworks.side_effect = request
    factory = install(monkeypatch, client)
    try:
        results = await asyncio.gather(
            *(manager.request("get_homeworks") for _ in range(8))
        )
        assert len(results) == 8
        assert peak == 1
        assert factory.call_count == client.login.await_count == 1
    finally:
        await manager.close()


@pytest.mark.anyio
async def test_a_cancelled_caller_does_not_cancel_the_shared_login(
    manager, monkeypatch
):
    client = Client()
    started, finish = asyncio.Event(), asyncio.Event()

    async def login():
        started.set()
        await finish.wait()
        return SUCCESS

    client.login.side_effect = login
    install(monkeypatch, client)
    first = asyncio.create_task(manager.get_client())
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    finish.set()
    try:
        assert await manager.get_client() is client
        assert client.login.await_count == 1
    finally:
        await manager.close()


@pytest.mark.anyio
async def test_concurrent_failed_login_counts_once_and_arms_backoff(
    manager, monkeypatch
):
    client = Client()
    client.login.side_effect = LoginRefused("Login refused")
    factory = install(monkeypatch, client)
    errors = await asyncio.gather(
        *(manager.get_client() for _ in range(8)), return_exceptions=True
    )
    assert all(isinstance(exc, CredentialsRejected) for exc in errors)
    assert factory.call_count == 1
    assert manager.status()["credential_failures"] == 1
    client.close.assert_awaited_once()
    with pytest.raises(LoginBackoff):
        await manager.get_client()


@pytest.mark.anyio
async def test_network_errors_do_not_count_as_bad_credentials(manager, monkeypatch):
    client = Client()
    client.login.side_effect = ConnectionError("private-password")
    install(monkeypatch, client)
    with pytest.raises(EDSessionError) as caught:
        await manager.get_client()
    assert "private-password" not in str(caught.value)
    assert manager.status()["credential_failures"] == 0


@pytest.mark.anyio
async def test_missing_student_is_not_treated_as_bad_credentials(manager, monkeypatch):
    client = Client(
        result={"code": 200, "data": {"accounts": [{"id": 1, "typeCompte": "A"}]}}
    )
    install(monkeypatch, client)
    with pytest.raises(AccountUnavailable):
        await manager.get_client()
    assert manager.eleve_id is None
    assert manager.status()["credential_failures"] == 0


@pytest.mark.anyio
async def test_login_network_timeout_cleans_up_and_allows_recovery(
    manager, monkeypatch
):
    client = Client()
    manager.settings.ed_login_timeout = 0.01

    async def hung():
        await asyncio.Event().wait()

    client.login.side_effect = hung
    install(monkeypatch, client)
    with pytest.raises(EDSessionError):
        await manager.get_client()
    await manager.login_task
    assert manager.client is None
    assert manager.status()["consecutive_failures"] == 1
    assert manager.status()["credential_failures"] == 0


@pytest.mark.anyio
async def test_expired_token_reconnects_once(manager, monkeypatch):
    old, fresh = Client(), Client()
    old.get_homeworks.side_effect = SessionExpired("expired", code=525)
    factory = install(monkeypatch, old, fresh)
    try:
        assert (await manager.request("get_homeworks"))["code"] == 200
        assert factory.call_count == 2
        assert old.get_homeworks.await_count == fresh.get_homeworks.await_count == 1
        old.close.assert_awaited_once()
        assert manager.status()["logged_in"] is True
    finally:
        await manager.close()


@pytest.mark.anyio
async def test_a_rejected_refreshed_token_stops_reauth_loops(manager, monkeypatch):
    old, fresh = Client(), Client()
    old.get_homeworks.side_effect = fresh.get_homeworks.side_effect = SessionExpired(
        "expired"
    )
    factory = install(monkeypatch, old, fresh)
    with pytest.raises(EDSessionError):
        await manager.request("get_homeworks")
    assert manager.eleve_id is None
    assert factory.call_count == 2
    with pytest.raises(LoginBackoff):
        await manager.request("get_homeworks")
    assert factory.call_count == 2


@pytest.mark.anyio
async def test_data_network_error_does_not_reauthenticate(manager, monkeypatch):
    client = Client()
    client.get_homeworks.side_effect = ConnectionError("private-token")
    factory = install(monkeypatch, client)
    try:
        with pytest.raises(EDSessionError) as caught:
            await manager.request("get_homeworks")
        assert "private-token" not in str(caught.value)
        assert factory.call_count == 1
        assert client.get_homeworks.await_count == 1
    finally:
        await manager.close()


@pytest.mark.anyio
async def test_mfa_returns_promptly_and_user_time_does_not_expire_login(
    manager, monkeypatch
):
    client = Client()
    manager.settings.ed_login_timeout = 0.03

    async def login():
        manager.qcm_json["question"] = ["yes", "no"]
        await client.callback(manager.qcm_json)
        assert manager.qcm_json["question"] == ["yes"]
        return SUCCESS

    client.login.side_effect = login
    install(monkeypatch, client)
    try:
        with pytest.raises(MfaRequired):
            await manager.get_client()
        await asyncio.sleep(0.06)
        assert not manager.login_task.done()
        assert manager.submit_mfa("yes")[0]
        assert await manager.get_client() is client
        assert json.loads(manager.qcm_file.read_text()) == {"question": ["yes"]}
    finally:
        await manager.close()


@pytest.mark.anyio
async def test_abandoned_qcm_is_cleared_and_not_reused_as_an_answer(
    manager, monkeypatch
):
    client = Client()
    manager.settings.ed_mfa_timeout = 0.01

    async def login():
        manager.qcm_json["question"] = ["yes", "no"]
        await client.callback(manager.qcm_json)

    client.login.side_effect = login
    install(monkeypatch, client)
    with pytest.raises(MfaRequired):
        await manager.get_client()
    await manager.login_task
    assert manager.get_pending_mfa() is None
    assert manager.client is None
    assert manager.status()["credential_failures"] == 0
    assert manager.submit_mfa("yes")[0] is False


def test_qcm_write_failure_preserves_previous_file_and_pending_question(
    manager, monkeypatch
):
    manager.qcm_file.write_text('{"old":["answer"]}')
    manager.qcm_json = {"old": ["answer"], "question": ["yes", "no"]}
    manager.pending_question = "question"
    manager.pending_propositions = ["yes", "no"]
    before = manager.qcm_file.read_bytes()
    monkeypatch.setattr(
        ed_session.os,
        "replace",
        lambda *args: (_ for _ in ()).throw(OSError("disk full")),
    )
    assert manager.submit_mfa("yes")[0] is False
    assert manager.qcm_file.read_bytes() == before
    assert manager.qcm_json["question"] == ["yes", "no"]
    assert manager.pending_question == "question"
    assert not list(manager.qcm_file.parent.glob(".qcm.json.*"))


@pytest.mark.parametrize(
    "body", ["[]", "null", '{"q":"answer"}', '{"q":[]}', '{"q":[1]}']
)
def test_invalid_qcm_schema_is_ignored(settings, body):
    settings.qcm_file.write_text(body)
    assert ed_session.EDSessionManager(settings).qcm_json == {}


def test_relative_qcm_path_does_not_depend_on_working_directory(monkeypatch, tmp_path):
    from config import WORKSPACE_ROOT, Settings

    monkeypatch.chdir(tmp_path)
    assert (
        Settings(_env_file=None, ED_QCM_FILE="ecoledirecte/qcm.json").qcm_file
        == WORKSPACE_ROOT / "ecoledirecte/qcm.json"
    )


@pytest.mark.anyio
async def test_no_data_upstream_code_is_normalized(manager, monkeypatch):
    client = Client(request_result={"code": 210, "data": []})
    install(monkeypatch, client)
    try:
        assert (await manager.request("get_homeworks"))["data"] is None
    finally:
        await manager.close()


@pytest.mark.anyio
async def test_request_timeout_leaves_no_hanging_read(manager, monkeypatch):
    client = Client()
    stopped = asyncio.Event()

    async def hung(**kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    client.get_homeworks.side_effect = hung
    install(monkeypatch, client)
    try:
        with pytest.raises(EDSessionError, match="timed out"):
            await manager.request("get_homeworks")
        assert stopped.is_set()
        assert client.login.await_count == 1
    finally:
        await manager.close()


@pytest.mark.anyio
async def test_waiting_for_a_busy_session_also_has_a_deadline(manager, monkeypatch):
    factory = install(monkeypatch, Client())
    manager.settings.ed_request_timeout = 0.01
    await manager._request_lock.acquire()
    try:
        with pytest.raises(EDSessionError, match="timed out"):
            await manager.request("get_homeworks")
        factory.assert_not_called()
    finally:
        manager._request_lock.release()
