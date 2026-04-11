from __future__ import annotations

from typing import Any, cast

from fastapi.testclient import TestClient

from client.application.auth import AuthenticatedSession
from client.application.conversation import (
    ConversationListProjection,
    OpenConversationRoute,
    OpenConversationTransition,
)
from client.application.runtime import ClientRuntime
from client.ui.contracts import ChatHistoryResult, SendResult, UIBanner, UIScreenState
from client.use_cases.login import LoginFailed
from client.use_cases.results import Success
from client.web.app import create_app
from client.web.routes import WebAdapter
from tests.secrets import TEST_ACCOUNT_PASSWORD


def test_web_app_exposes_login_and_conversation_routes() -> None:
    client = TestClient(create_app())

    login_response = client.get("/web/login")
    conversations_response = client.get("/web/conversations", follow_redirects=False)

    assert login_response.status_code == 200
    assert "Login" in login_response.text

    assert conversations_response.status_code == 303
    assert conversations_response.headers["location"] == "/web/login"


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


def test_web_conversations_redirects_when_not_authenticated() -> None:
    client = TestClient(create_app())

    response = client.get("/web/conversations", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/web/login"


def test_web_conversations_renders_projection_for_authenticated_runtime() -> None:
    async def _load_projection(**kwargs: Any) -> ConversationListProjection:
        runtime = cast(ClientRuntime, kwargs["runtime"])
        assert runtime.username == "alice"
        return ConversationListProjection(
            conversations=[
                {
                    "id": "conv-1",
                    "peer_id": "bob-id",
                    "peer_username": "bob",
                    "last_message_at": 123,
                    "unread_count": 2,
                }
            ],
            peer_usernames={"bob-id": "bob"},
        )

    adapter = WebAdapter(
        runtime=ClientRuntime(username="alice", client=cast(Any, object())),
        server_url="https://example.test",
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        load_conversation_list_projection_fn=_load_projection,
    )
    client = TestClient(create_app(adapter=adapter))

    response = client.get("/web/conversations")

    assert response.status_code == 200
    assert "Conversations for alice" in response.text
    assert "bob" in response.text
    assert "unread=2" in response.text


def test_web_open_conversation_redirects_when_not_authenticated() -> None:
    client = TestClient(create_app())

    response = client.get("/web/conversations/conv-1", follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/web/login"


def test_web_open_conversation_renders_history_for_authenticated_runtime() -> None:
    recorded: dict[str, Any] = {}

    async def _open_conversation_transition(**kwargs: Any) -> OpenConversationTransition:
        recorded["open"] = kwargs
        return OpenConversationTransition(
            route=OpenConversationRoute(
                conversation_id="conv-1",
                peer_id="bob-id",
                peer_username="bob",
                my_user_id="alice-id",
            ),
            result=Success(),
        )

    async def _load_chat_history_state(**kwargs: Any) -> ChatHistoryResult:
        recorded["history"] = kwargs
        return ChatHistoryResult(
            state=UIScreenState(kind="ok"),
            messages=(
                {
                    "author_id": "bob-id",
                    "body": "hello",
                    "sent_at": 123,
                },
            ),
        )

    adapter = WebAdapter(
        runtime=ClientRuntime(username="alice", client=cast(Any, object())),
        server_url="https://example.test",
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        user_id="alice-id",
        peer_usernames={"bob-id": "bob"},
        open_conversation_transition_fn=_open_conversation_transition,
        load_chat_history_state_fn=_load_chat_history_state,
    )
    client = TestClient(create_app(adapter=adapter))

    response = client.get("/web/conversations/conv-1?peer_id=bob-id&peer_username=bob")

    assert response.status_code == 200
    assert "Conversation with bob" in response.text
    assert "hello" in response.text
    assert recorded["open"]["selection"].conversation_id == "conv-1"
    assert recorded["open"]["selection"].peer_id == "bob-id"
    assert recorded["history"]["conversation_id"] == "conv-1"


def test_web_send_message_redirects_when_not_authenticated() -> None:
    client = TestClient(create_app())

    response = client.post(
        "/web/conversations/conv-1/messages",
        data={"peer_id": "bob-id", "peer_username": "bob", "text": "hello"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/web/login"


def test_web_send_message_redirects_back_to_detail_on_success() -> None:
    recorded: dict[str, Any] = {}

    async def _send_message_state(**kwargs: Any) -> SendResult:
        recorded.update(kwargs)
        return SendResult(ok=True, state=UIScreenState(kind="ok"), sent_at=456)

    adapter = WebAdapter(
        runtime=ClientRuntime(username="alice", client=cast(Any, object())),
        server_url="https://example.test",
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        user_id="alice-id",
        send_message_state_fn=_send_message_state,
    )
    client = TestClient(create_app(adapter=adapter))

    response = client.post(
        "/web/conversations/conv-1/messages",
        data={"peer_id": "bob-id", "peer_username": "bob", "text": "hello"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert (
        response.headers["location"] == "/web/conversations/conv-1?peer_id=bob-id&peer_username=bob"
    )
    assert recorded["conversation_id"] == "conv-1"
    assert recorded["peer_id"] == "bob-id"
    assert recorded["plaintext"] == "hello"


def test_web_send_message_renders_error_on_expected_failure() -> None:
    async def _send_message_state(**_kwargs: Any) -> SendResult:
        return SendResult(
            ok=False,
            state=UIScreenState(
                kind="error",
                primary_banner=UIBanner(
                    code="server_error",
                    severity="error",
                    title="server",
                    message="send failed",
                ),
                banners=(
                    UIBanner(
                        code="server_error",
                        severity="error",
                        title="server",
                        message="send failed",
                    ),
                ),
            ),
        )

    adapter = WebAdapter(
        runtime=ClientRuntime(username="alice", client=cast(Any, object())),
        server_url="https://example.test",
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        user_id="alice-id",
        send_message_state_fn=_send_message_state,
    )
    client = TestClient(create_app(adapter=adapter))

    response = client.post(
        "/web/conversations/conv-1/messages",
        data={"peer_id": "bob-id", "peer_username": "bob", "text": "hello"},
    )

    assert response.status_code == 400
    assert "send failed" in response.text


def test_web_login_sessions_are_isolated_per_browser_client() -> None:
    async def _login_into_runtime(**kwargs: Any) -> AuthenticatedSession:
        runtime = cast(ClientRuntime, kwargs["runtime"])
        username = cast(str, kwargs["username"])
        runtime.username = username
        runtime.client = cast(Any, object())
        return AuthenticatedSession(
            password=TEST_ACCOUNT_PASSWORD,
            user_id=f"{username}-id",
        )

    def _adapter_factory() -> WebAdapter:
        return WebAdapter(
            runtime=ClientRuntime(),
            server_url="https://example.test",
            verify_tls=True,
            ca_cert=None,
            pin_sha256=None,
            login_into_runtime_fn=_login_into_runtime,
            login_context_factory=lambda: cast(Any, object()),
            rehydrate_outbound_counters_fn=lambda _sessions: {},
            load_conversation_list_projection_fn=lambda **_kwargs: _async_value(
                ConversationListProjection(conversations=[], peer_usernames={})
            ),
        )

    app = create_app(adapter_factory=_adapter_factory)
    alice_client = TestClient(app)
    bob_client = TestClient(app)

    alice_login = alice_client.post(
        "/web/login",
        data={"username": "alice", "password": TEST_ACCOUNT_PASSWORD, "totp_code": "123456"},
        follow_redirects=False,
    )
    bob_login = bob_client.post(
        "/web/login",
        data={"username": "bob", "password": TEST_ACCOUNT_PASSWORD, "totp_code": "123456"},
        follow_redirects=False,
    )

    assert alice_login.status_code == 303
    assert bob_login.status_code == 303

    alice_conversations = alice_client.get("/web/conversations")
    bob_conversations = bob_client.get("/web/conversations")

    assert "Conversations for alice" in alice_conversations.text
    assert "Conversations for bob" in bob_conversations.text


async def _async_value(value: Any) -> Any:
    return value
