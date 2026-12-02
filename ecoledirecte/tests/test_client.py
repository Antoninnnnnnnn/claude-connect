import pytest
from ed_client import (
    EDClient,
    LoginRefused,
    SessionExpired,
    UpstreamClient,
    UpstreamError,
)


class Response:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status

    async def json(self, **kwargs):
        if isinstance(self.body, Exception):
            raise self.body
        return self.body


@pytest.mark.anyio
@pytest.mark.parametrize("code", [200, 210, 250])
async def test_login_allows_success_no_data_and_mfa(code):
    await EDClient.check_response(
        Response({"code": code}), "/login.awp", bypassMFA=True
    )


@pytest.mark.anyio
@pytest.mark.parametrize("code", [250, 505, 520, 525])
async def test_data_auth_errors_return_to_the_session_manager(code):
    with pytest.raises(SessionExpired):
        await EDClient.check_response(Response({"code": code}), "/notes.awp")


@pytest.mark.anyio
async def test_refused_login_never_exposes_the_payload_or_raw_error():
    with pytest.raises(LoginRefused) as caught:
        await EDClient.check_response(
            Response({"code": 505, "message": "private-session-token"}),
            "/login.awp",
            payload='data={"motdepasse":"private-password"}',
            bypassMFA=True,
        )
    assert caught.value.code == 505
    assert "private" not in str(caught.value)


@pytest.mark.anyio
@pytest.mark.parametrize(
    "body,status",
    [
        (ValueError("private"), 503),
        ([], 200),
        ({"code": 200}, 500),
        ({"code": 517}, 200),
        ({"code": 999}, 200),
    ],
)
async def test_upstream_protocol_failures_are_safe(body, status):
    with pytest.raises(UpstreamError) as caught:
        await EDClient.check_response(Response(body, status), "/test")
    assert "private" not in str(caught.value)


@pytest.mark.anyio
async def test_network_failure_does_not_trigger_an_implicit_login():
    from aiohttp import ServerDisconnectedError

    class Session:
        calls = 0

        async def post(self, **kwargs):
            self.calls += 1
            raise ServerDisconnectedError()

    client = EDClient("user", "pass", {})
    client._session = Session()
    with pytest.raises(ServerDisconnectedError):
        await client.get_homeworks("student")
    assert client._session.calls == 1


@pytest.mark.anyio
async def test_a_wrong_saved_qcm_answer_cannot_loop_forever(monkeypatch):
    async def wrong_answer(self, proposition):
        return {}

    monkeypatch.setattr(UpstreamClient, "__post_qcm_connexion__", wrong_answer)
    with pytest.raises(LoginRefused):
        await EDClient("user", "pass", {}).__post_qcm_connexion__("encoded-answer")


@pytest.mark.anyio
async def test_message_detail_uses_the_authenticated_session_and_version():
    import json

    class MessageResponse(Response):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class Session:
        def post(self, url, **kwargs):
            self.url = url
            self.kwargs = kwargs
            return MessageResponse(
                {"code": 200, "data": {"id": 7, "content": "message"}}
            )

    client = EDClient("user", "password", {}, api_version="test-version")
    client._session = Session()
    result = await client.get_message("student", 7, "2026-2027")
    assert result["data"]["id"] == 7
    assert client._session.url.endswith("/eleves/student/messages/7.awp")
    assert client._session.kwargs["params"] == {
        "verbe": "get",
        "mode": "destinataire",
        "v": "test-version",
    }
    assert json.loads(client._session.kwargs["data"]["data"]) == {
        "anneeMessages": "2026-2027"
    }
