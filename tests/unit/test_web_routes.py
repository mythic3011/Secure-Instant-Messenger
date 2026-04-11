from __future__ import annotations

from typing import Any, cast

from fastapi.testclient import TestClient

from client.application.auth import AuthenticatedSession
from client.application.runtime import ClientRuntime
from client.use_cases.login import LoginFailed
from client.web.app import create_app
from client.web.routes import WebAdapter
from tests.secrets import TEST_ACCOUNT_PASSWORD


def test_web_app_exposes_login_and_conversation_routes() -> None:
    client = TestClient(create_app())

    login_response = client.get("/web/login")
    conversations_response = client.get("/web/conversations")

    assert login_response.status_code == 200
    assert "Login" in login_response.text

    assert conversations_response.status_code == 200
    assert "Conversations" in conversations_response.text


def test_web_login_post_redirects_on_success() -> None:
    recorded: dict[str, Any] = {}

    async def _login_into_runtime(**kwargs: Any) -> AuthenticatedSession:
        recorded.update(kwargs)
        runtime = cast(ClientRuntime, kwargs["runtime"])
        runtime.username = cast(str, kwargs["username"])
        runtime.client = cast(Any, object())
        return AuthenticatedSession(password=TEST_ACCOUNT_PASSWORD, user_id="alice-id")

    adapter = WebAdapter(
        runtime=ClientRuntime(),
        server_url="https://example.test",
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        login_into_runtime_fn=_login_into_runtime,
        login_context_factory=lambda: cast(Any, object()),
        rehydrate_outbound_counters_fn=lambda _sessions: {},
    )
    client = TestClient(create_app(adapter=adapter))

    response = client.post(
        "/web/login",
        data={"username": "alice", "password": TEST_ACCOUNT_PASSWORD, "totp_code": "123456"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/web/conversations"
    assert recorded["username"] == "alice"
    assert recorded["password"] == TEST_ACCOUNT_PASSWORD
    assert recorded["totp_code"] == "123456"
    assert adapter.runtime.username == "alice"
    assert adapter.password == TEST_ACCOUNT_PASSWORD
    assert adapter.user_id == "alice-id"


def test_web_login_post_renders_error_on_expected_failure() -> None:
    async def _login_into_runtime(**_kwargs: Any) -> LoginFailed:
        return LoginFailed(message="Login failed")

    adapter = WebAdapter(
        runtime=ClientRuntime(),
        server_url="https://example.test",
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        login_into_runtime_fn=_login_into_runtime,
        login_context_factory=lambda: cast(Any, object()),
        rehydrate_outbound_counters_fn=lambda _sessions: {},
    )
    client = TestClient(create_app(adapter=adapter))

    response = client.post(
        "/web/login",
        data={"username": "alice", "password": TEST_ACCOUNT_PASSWORD, "totp_code": "123456"},
    )

    assert response.status_code == 401
    assert "Login failed" in response.text
    assert adapter.runtime.username == ""
