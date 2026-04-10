from __future__ import annotations

import asyncio
import base64
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest
from textual.css.query import NoMatches

from client.api.client import IMClientConnectionError, IMClientError
from client.application.auth_orchestrator import AuthenticatedSession
from client.application.chat_orchestrator import OutgoingMessageProjection
from client.application.websocket_orchestrator import (
    ConversationRefreshProjection,
    IncomingMessageApplied,
    IncomingMessagePipelineResult,
)
from client.crypto.session import (
    DHKeypair,
    IdentityKeyCache,
    IdentityKeypair,
    InvalidPeerBundleError,
    KeyChangeWarning,
    LocalStorageSecurityError,
    make_key_signature,
)
from client.ui import app as app_module
from client.ui.app import IMApp
from client.ui.contracts import (
    ChatHistoryResult,
    ConversationSummaryViewModel,
    SendResult,
    TrustViewModel,
    UIBanner,
    UIScreenState,
)
from client.ui.screens.chat import ChatScreen
from client.ui.screens.conversations import ConversationItem, ConversationListScreen
from client.ui.screens.friends import FriendsScreen
from client.ui.screens.login import LoginScreen
from client.ui.screens.settings import SettingsScreen
from client.use_cases.friends import FriendRequestHandled, PendingRequestsLoaded
from client.use_cases.results import ServerFailure
from shared.protocol import FetchMessagesResponse, FriendRequestStatus, MessageEnvelope
from tests.secrets import TEST_ACCOUNT_PASSWORD


class _FakeStatic:
    def __init__(self) -> None:
        self.value = ""
        self.classes: set[str] = set()

    def update(self, value: str) -> None:
        self.value = value

    def add_class(self, *classes: str) -> None:
        self.classes.update(classes)

    def remove_class(self, *classes: str) -> None:
        for class_name in classes:
            self.classes.discard(class_name)


class _FakeButton:
    def __init__(self, button_id: str) -> None:
        self.id = button_id
        self.disabled = False


class _FakeListView:
    def __init__(self) -> None:
        self.items: list[object] = []
        self.scrolled = False

    def clear(self) -> None:
        self.items.clear()

    def append(self, item: object) -> None:
        self.items.append(item)

    def scroll_end(self, animate: bool = False) -> None:
        self.scrolled = True


class _FakeFriendsScreen:
    def __init__(self) -> None:
        self.pending_payloads: list[list[dict]] = []
        self.error = ""
        self.status = ""

    def populate_pending(self, requests: list[dict]) -> None:
        self.pending_payloads.append(requests)

    def show_error(self, msg: str) -> None:
        self.error = msg
        self.status = ""

    def show_status(self, msg: str) -> None:
        self.status = msg
        self.error = ""


class _FakeLoginScreen:
    def __init__(self) -> None:
        self.error = _FakeStatic()

    def query_one(self, selector: str, *_args, **_kwargs):
        if selector == "#error":
            return self.error
        msg = f"unexpected selector: {selector}"
        raise KeyError(msg)


class _FakeRegisterScreen:
    def __init__(self, *, query_error: Exception | None = None) -> None:
        self.error = _FakeStatic()
        self._query_error = query_error
        self.totp_uri: str | None = None

    def query_one(self, selector: str, *_args, **_kwargs):
        if selector == "#error":
            if self._query_error is not None:
                raise self._query_error
            return self.error
        msg = f"unexpected selector: {selector}"
        raise KeyError(msg)

    def show_totp_setup(self, totp_uri: str) -> None:
        self.totp_uri = totp_uri


def _patch_chat_widgets(
    monkeypatch: pytest.MonkeyPatch,
    chat: ChatScreen,
) -> tuple[_FakeStatic, _FakeListView, _FakeButton]:
    warning = _FakeStatic()
    messages = _FakeListView()
    send_button = _FakeButton("btn_send")
    widgets = {
        "#warning": warning,
        "#messages": messages,
        "#btn_send": send_button,
    }
    monkeypatch.setattr(chat, "query_one", lambda selector, *_args, **_kwargs: widgets[selector])
    return warning, messages, send_button


def _patch_settings_widgets(
    monkeypatch: pytest.MonkeyPatch, settings: SettingsScreen
) -> dict[str, _FakeStatic]:
    widgets = {
        "#fingerprint": _FakeStatic(),
        "#trust_state": _FakeStatic(),
        "#trust_badge": _FakeStatic(),
        "#trust_hint": _FakeStatic(),
        "#action_hint": _FakeStatic(),
        "#status": _FakeStatic(),
    }
    monkeypatch.setattr(
        settings, "query_one", lambda selector, *_args, **_kwargs: widgets[selector]
    )
    return widgets


def _imclient_error(status_code: int, detail: str) -> IMClientError:
    return IMClientError(status_code, f'{{"detail":"{detail}"}}')


def _as_any(value: object) -> Any:
    return cast(Any, value)


def _identity_cache_raw(value: dict[str, dict[str, object]]) -> dict[str, object]:
    return cast(dict[str, object], value)


def _history_envelope(
    *,
    message_id: str,
    sender_id: str,
    recipient_id: str = "alice-id",
    conversation_id: str = "conv-1",
    counter: int = 0,
    sent_at: int = 100,
    eph_pub_b64: str | None = None,
    conv_dh_pub_b64: str | None = None,
) -> MessageEnvelope:
    return MessageEnvelope(
        id=message_id,
        sender_id=sender_id,
        recipient_id=recipient_id,
        conversation_id=conversation_id,
        counter=counter,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"ciphertext").decode(),
        eph_pub_b64=eph_pub_b64,
        conv_dh_pub_b64=conv_dh_pub_b64,
        chain_index=counter,
        sent_at=sent_at,
    )


@pytest.mark.asyncio
async def test_chat_history_local_decrypt_failure_is_handled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warning_events: list[tuple[tuple, dict]] = []

    async def _raise_get_messages(*_args, **_kwargs):
        raise LocalStorageSecurityError("broken local history")

    monkeypatch.setattr("client.state.store.get_messages", _raise_get_messages)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    result = await app.load_chat_history_state("conv-1")

    chat = ChatScreen("conv-1", "bob", "bob", "alice")
    warning_widget, messages, send_button = _patch_chat_widgets(monkeypatch, chat)
    chat.render_history_result(result)

    assert result.state.kind == "degraded"
    assert result.state.primary_banner is not None
    assert result.state.primary_banner.code == "local_history_unavailable"
    assert warning_events
    assert "Local chat history is unavailable" in warning_widget.value
    assert len(messages.items) == 1
    assert send_button.disabled is False


@pytest.mark.asyncio
async def test_chat_history_request_syncs_before_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    chat = ChatScreen("conv-1", "bob-id", "bob", "alice-id")
    app._screen_stack.append(chat)  # type: ignore[attr-defined]
    call_order: list[str] = []
    result = ChatHistoryResult(state=UIScreenState(kind="ok"), messages=())
    rendered: list[ChatHistoryResult] = []

    async def _sync_history(conversation_id: str) -> None:
        call_order.append(f"sync:{conversation_id}")

    async def _load_history(conversation_id: str) -> ChatHistoryResult:
        call_order.append(f"load:{conversation_id}")
        return result

    monkeypatch.setattr(app, "_sync_chat_history_from_server", _sync_history)
    monkeypatch.setattr(app, "load_chat_history_state", _load_history)
    monkeypatch.setattr(chat, "render_history_result", lambda history: rendered.append(history))

    await app.on_chat_screen_request_history(SimpleNamespace(conversation_id="conv-1"))

    assert call_order == ["sync:conv-1", "load:conv-1"]
    assert rendered == [result]


@pytest.mark.asyncio
async def test_history_sync_processes_oldest_peer_messages_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = _as_any(SimpleNamespace(fetch_messages=None))
    app._user_id = "alice-id"
    processed: list[str] = []

    newest_own = _history_envelope(message_id="msg-3", sender_id="alice-id", sent_at=300)
    middle_peer = _history_envelope(message_id="msg-2", sender_id="bob-id", sent_at=200)
    oldest_peer = _history_envelope(message_id="msg-1", sender_id="bob-id", sent_at=100)

    async def _fetch_messages(
        _conversation_id: str,
        before_id: str | None = None,
        limit: int = 50,
    ) -> FetchMessagesResponse:
        assert before_id is None
        assert limit == 50
        return FetchMessagesResponse(
            messages=[newest_own, middle_peer, oldest_peer],
            has_more=False,
            next_cursor=None,
        )

    async def _store_history(envelope: MessageEnvelope) -> None:
        processed.append(envelope.id)

    monkeypatch.setattr(app._runtime.client, "fetch_messages", _fetch_messages)
    monkeypatch.setattr(app, "_store_fetched_history_envelope", _store_history)

    await app._sync_chat_history_from_server("conv-1")

    assert processed == ["msg-1", "msg-2"]


@pytest.mark.asyncio
async def test_history_sync_pages_all_messages_oldest_to_newest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = _as_any(SimpleNamespace(fetch_messages=None))
    app._user_id = "alice-id"
    processed: list[str] = []
    cursors: list[str | None] = []

    page_one = [
        _history_envelope(message_id="msg-4", sender_id="alice-id", sent_at=400),
        _history_envelope(message_id="msg-3", sender_id="bob-id", sent_at=300),
    ]
    page_two = [
        _history_envelope(message_id="msg-2", sender_id="bob-id", sent_at=200),
        _history_envelope(message_id="msg-1", sender_id="bob-id", sent_at=100),
    ]

    async def _fetch_messages(
        _conversation_id: str,
        before_id: str | None = None,
        limit: int = 50,
    ) -> FetchMessagesResponse:
        assert limit == 50
        cursors.append(before_id)
        if before_id is None:
            return FetchMessagesResponse(
                messages=page_one,
                has_more=True,
                next_cursor="msg-3",
            )
        if before_id == "msg-3":
            return FetchMessagesResponse(
                messages=page_two,
                has_more=False,
                next_cursor=None,
            )
        msg = f"unexpected cursor: {before_id}"
        raise AssertionError(msg)

    async def _store_history(envelope: MessageEnvelope) -> None:
        processed.append(envelope.id)

    monkeypatch.setattr(app._runtime.client, "fetch_messages", _fetch_messages)
    monkeypatch.setattr(app, "_store_fetched_history_envelope", _store_history)

    await app._sync_chat_history_from_server("conv-1")

    assert cursors == [None, "msg-3"]
    assert processed == ["msg-1", "msg-2", "msg-3"]


@pytest.mark.asyncio
async def test_store_fetched_history_envelope_bootstraps_session_and_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = _as_any(SimpleNamespace(get_keys=None, send_ack=None))
    app._user_id = "alice-id"
    app._runtime.local_keys = _as_any(SimpleNamespace(identity_kp=object(), dh_kp=object()))
    app._peer_usernames = {"bob-id": "bob"}
    persisted: list[str] = []
    saved_messages: list[dict[str, object]] = []
    upserted: list[dict[str, object]] = []
    acked: list[tuple[str, str]] = []

    envelope = _history_envelope(
        message_id="msg-1",
        sender_id="bob-id",
        counter=0,
        sent_at=100,
        eph_pub_b64=base64.b64encode(b"peer-eph").decode(),
        conv_dh_pub_b64=base64.b64encode(b"peer-conv").decode(),
    )
    peer_identity = IdentityKeypair.generate()
    peer_dh = DHKeypair.generate()

    async def _get_keys(_peer_username: str):
        return SimpleNamespace(
            identity_pub_b64=base64.b64encode(peer_identity.public_bytes()).decode(),
            dh_pub_b64=base64.b64encode(peer_dh.public_bytes()).decode(),
            key_sig_b64=base64.b64encode(make_key_signature(peer_identity, peer_dh)).decode(),
            user_id="bob-id",
            username="bob",
            uploaded_at=123,
        )

    async def _save_message(**kwargs) -> None:
        saved_messages.append(kwargs)

    async def _upsert_conversation(**kwargs) -> None:
        upserted.append(kwargs)

    async def _send_ack(ack) -> None:
        acked.append((ack.message_id, ack.conversation_id))

    monkeypatch.setattr(app._runtime.client, "get_keys", _get_keys)
    monkeypatch.setattr(app._runtime.client, "send_ack", _send_ack)
    monkeypatch.setattr(
        app_module,
        "derive_session_key_as_responder",
        lambda **_kwargs: SimpleNamespace(
            raw=b"k" * 32,
            conversation_id="conv-1",
            peer_id="bob-id",
        ),
    )
    monkeypatch.setattr(
        app_module,
        "derive_ratchet_chains",
        lambda *_args, **_kwargs: (SimpleNamespace(), SimpleNamespace()),
    )
    monkeypatch.setattr(app_module, "decrypt_envelope", lambda **_kwargs: "hello from history")
    monkeypatch.setattr(app_module, "save_message", _save_message)
    monkeypatch.setattr(app_module, "upsert_conversation", _upsert_conversation)
    monkeypatch.setattr(app, "_persist_sessions", lambda: persisted.append("persist"))

    await app._store_fetched_history_envelope(envelope)

    assert "conv-1" in app._runtime.sessions
    assert saved_messages == [
        {
            "id": "msg-1",
            "conversation_id": "conv-1",
            "sender_id": "bob-id",
            "recipient_id": "alice-id",
            "counter": 0,
            "plaintext": "hello from history",
            "sent_at": 100,
            "ttl_seconds": None,
            "delivery_status": "delivered",
        }
    ]
    assert upserted[0]["peer_username"] == "bob"
    assert persisted == ["persist", "persist"]
    assert acked == [("msg-1", "conv-1")]


@pytest.mark.asyncio
async def test_store_fetched_history_envelope_invalid_bootstrap_material_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = _as_any(SimpleNamespace(get_keys=None, send_ack=None))
    app._user_id = "alice-id"
    app._runtime.local_keys = _as_any(SimpleNamespace(identity_kp=object(), dh_kp=object()))
    app._peer_usernames = {"bob-id": "bob"}
    warning_events: list[tuple[tuple, dict]] = []
    saved_messages: list[dict[str, object]] = []
    acked: list[tuple[str, str]] = []

    envelope = _history_envelope(
        message_id="msg-bad",
        sender_id="bob-id",
        counter=0,
        sent_at=100,
        eph_pub_b64="***not-base64***",
        conv_dh_pub_b64=base64.b64encode(b"peer-conv").decode(),
    )

    async def _get_keys(_peer_username: str):
        return SimpleNamespace(
            identity_pub_b64=base64.b64encode(b"peer-identity").decode(),
            dh_pub_b64=base64.b64encode(b"peer-dh").decode(),
            key_sig_b64=base64.b64encode(b"bad-signature").decode(),
            user_id="bob-id",
            username="bob",
            uploaded_at=123,
        )

    async def _save_message(**kwargs) -> None:
        saved_messages.append(kwargs)

    async def _send_ack(ack) -> None:
        acked.append((ack.message_id, ack.conversation_id))

    monkeypatch.setattr(app._runtime.client, "get_keys", _get_keys)
    monkeypatch.setattr(app._runtime.client, "send_ack", _send_ack)
    monkeypatch.setattr(app_module, "save_message", _save_message)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._store_fetched_history_envelope(envelope)

    assert "conv-1" not in app._runtime.sessions
    assert saved_messages == []
    assert acked == []
    assert warning_events
    assert warning_events[0][0][0] == "history_sync_peer_bundle_rejected"


@pytest.mark.asyncio
async def test_send_message_missing_storage_key_is_handled(monkeypatch: pytest.MonkeyPatch) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = SimpleNamespace(send_message=None)  # type: ignore[assignment]
    app._user_id = "alice"
    warning_events: list[tuple[tuple, dict]] = []

    async def _send_message(_envelope) -> None:
        return None

    async def _ensure_session(*_args, **_kwargs):
        return SimpleNamespace(send_chain=object())

    async def _raise_save_message(**_kwargs) -> None:
        raise LocalStorageSecurityError("no storage key")

    monkeypatch.setattr(app._runtime.client, "send_message", _send_message)
    monkeypatch.setattr(app, "_ensure_session", _ensure_session)
    monkeypatch.setattr(
        app_module,
        "build_and_encrypt",
        lambda **_kwargs: SimpleNamespace(id="msg-1", eph_pub_b64=None, conv_dh_pub_b64=None),
    )
    monkeypatch.setattr(app_module, "save_message", _raise_save_message)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    result = await app.send_message_state(
        conversation_id="conv-1",
        peer_id="bob",
        plaintext="hello",
    )

    chat = ChatScreen("conv-1", "bob", "bob", "alice")
    warning_widget, messages, send_button = _patch_chat_widgets(monkeypatch, chat)
    chat.apply_send_result(result)

    assert result.ok is False
    assert result.state.kind == "blocked"
    assert result.state.primary_banner is not None
    assert result.state.primary_banner.code == "local_storage_unavailable"
    assert warning_events
    assert "Local secure storage is unavailable" in warning_widget.value
    assert messages.items == []
    assert send_button.disabled is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_code", "expected_message"),
    [
        (
            lambda: _imclient_error(409, "Peer key unavailable"),
            "server_error",
            "Peer key unavailable",
        ),
        (
            lambda: httpx.ConnectError("offline"),
            "network_unavailable",
            "The server is unreachable. Retry when the connection recovers.",
        ),
    ],
)
async def test_send_message_session_failure_is_surfaces_truthfully(
    monkeypatch: pytest.MonkeyPatch,
    exc_factory,
    expected_code: str,
    expected_message: str,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = SimpleNamespace(send_message=None)  # type: ignore[assignment]
    app._user_id = "alice"

    async def _raise_session(*_args, **_kwargs):
        raise exc_factory()

    monkeypatch.setattr(app, "_ensure_session", _raise_session)

    result = await app.send_message_state(
        conversation_id="conv-1",
        peer_id="bob",
        plaintext="hello",
    )

    assert result.ok is False
    assert result.state.primary_banner is not None
    assert result.state.primary_banner.code == expected_code
    assert result.state.primary_banner.message == expected_message
    assert result.state.primary_banner.code != "message_send_failed"


@pytest.mark.asyncio
async def test_ensure_session_propagates_key_fetch_failure() -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.local_keys = SimpleNamespace(identity_kp=object(), dh_kp=object())  # type: ignore[assignment]
    app._peer_usernames["bob-id"] = "bob"

    async def _raise_get_keys(_username: str):
        raise _imclient_error(404, "Peer key unavailable")

    app._runtime.client = _as_any(SimpleNamespace(get_keys=_raise_get_keys))

    with pytest.raises(IMClientError, match="Peer key unavailable"):
        await app._ensure_session("conv-1", "bob-id")


@pytest.mark.asyncio
async def test_send_message_invalid_peer_bundle_uses_generic_security_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = SimpleNamespace(send_message=None)  # type: ignore[assignment]
    app._user_id = "alice"

    async def _raise_session(*_args, **_kwargs):
        raise InvalidPeerBundleError("bad bundle")

    monkeypatch.setattr(app, "_ensure_session", _raise_session)

    result = await app.send_message_state(
        conversation_id="conv-1",
        peer_id="bob",
        plaintext="hello",
    )

    assert result.ok is False
    assert result.state.kind == "blocked"
    assert result.state.primary_banner is not None
    assert result.state.primary_banner.code == "message_send_blocked"
    assert (
        result.state.primary_banner.message
        == "Unable to verify peer key bundle. Session setup was blocked for your safety."
    )


@pytest.mark.asyncio
async def test_store_fetched_history_envelope_invalid_bundle_skips_without_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = _as_any(SimpleNamespace(get_keys=None, send_ack=None))
    app._user_id = "alice-id"
    app._runtime.local_keys = _as_any(SimpleNamespace(identity_kp=object(), dh_kp=object()))
    app._peer_usernames = {"bob-id": "bob"}
    warning_events: list[tuple[tuple, dict]] = []
    saved_messages: list[dict[str, object]] = []
    acked: list[tuple[str, str]] = []
    persisted: list[str] = []

    envelope = _history_envelope(
        message_id="msg-verify-fail",
        sender_id="bob-id",
        counter=0,
        sent_at=100,
        eph_pub_b64=base64.b64encode(b"peer-eph").decode(),
        conv_dh_pub_b64=base64.b64encode(b"peer-conv").decode(),
    )

    async def _get_keys(_peer_username: str):
        return SimpleNamespace(
            identity_pub_b64=base64.b64encode(b"peer-identity").decode(),
            dh_pub_b64=base64.b64encode(b"peer-dh").decode(),
            key_sig_b64=base64.b64encode(b"bad-signature").decode(),
            user_id="bob-id",
            username="bob",
            uploaded_at=123,
        )

    async def _save_message(**kwargs) -> None:
        saved_messages.append(kwargs)

    async def _send_ack(ack) -> None:
        acked.append((ack.message_id, ack.conversation_id))

    monkeypatch.setattr(app._runtime.client, "get_keys", _get_keys)
    monkeypatch.setattr(app._runtime.client, "send_ack", _send_ack)
    monkeypatch.setattr(app_module, "save_message", _save_message)
    monkeypatch.setattr(app, "_persist_sessions", lambda: persisted.append("persist"))
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._store_fetched_history_envelope(envelope)

    assert "conv-1" not in app._runtime.sessions
    assert saved_messages == []
    assert acked == []
    assert persisted == []
    assert warning_events


@pytest.mark.asyncio
async def test_store_fetched_history_envelope_rejects_mismatched_peer_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = _as_any(SimpleNamespace(get_keys=None, send_ack=None))
    app._user_id = "alice-id"
    app._runtime.local_keys = _as_any(SimpleNamespace(identity_kp=object(), dh_kp=object()))
    app._peer_usernames = {"bob-id": "bob"}
    warning_events: list[tuple[tuple, dict]] = []
    acked: list[tuple[str, str]] = []
    persisted: list[str] = []

    envelope = _history_envelope(
        message_id="msg-binding-fail",
        sender_id="bob-id",
        counter=0,
        sent_at=100,
        eph_pub_b64=base64.b64encode(b"peer-eph").decode(),
        conv_dh_pub_b64=base64.b64encode(b"peer-conv").decode(),
    )
    peer_identity = IdentityKeypair.generate()
    peer_dh = DHKeypair.generate()

    async def _get_keys(_peer_username: str):
        return SimpleNamespace(
            identity_pub_b64=base64.b64encode(peer_identity.public_bytes()).decode(),
            dh_pub_b64=base64.b64encode(peer_dh.public_bytes()).decode(),
            key_sig_b64=base64.b64encode(make_key_signature(peer_identity, peer_dh)).decode(),
            user_id="carol-id",
            username="carol",
            uploaded_at=123,
        )

    async def _send_ack(ack) -> None:
        acked.append((ack.message_id, ack.conversation_id))

    monkeypatch.setattr(app._runtime.client, "get_keys", _get_keys)
    monkeypatch.setattr(app._runtime.client, "send_ack", _send_ack)
    monkeypatch.setattr(app, "_persist_sessions", lambda: persisted.append("persist"))
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._store_fetched_history_envelope(envelope)

    assert "conv-1" not in app._runtime.sessions
    assert acked == []
    assert persisted == []
    assert warning_events
    assert warning_events[0][0][0] == "history_sync_peer_bundle_rejected"


@pytest.mark.asyncio
async def test_incoming_rekey_refresh_invalid_bundle_keeps_existing_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warning_events: list[tuple[tuple, dict]] = []
    original_identity = b"a" * 32
    cache = IdentityKeyCache(store={"bob-id": original_identity})
    cache.mark_verified("bob-id", original_identity)
    session = SimpleNamespace(
        session_key=SimpleNamespace(peer_id="bob-id"),
        recv_chain=object(),
        replay_protector=object(),
        identity_key_cache=cache,
    )
    app._runtime.sessions["conv-1"] = cast(Any, session)
    app._user_id = "alice-id"
    app._runtime.client = _as_any(SimpleNamespace(get_keys=None))
    app._peer_usernames["bob-id"] = "bob"
    app._screen_stack.append(_FakeLoginScreen())  # type: ignore[attr-defined]

    envelope = MessageEnvelope(
        id="msg-1",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        eph_pub_b64=base64.b64encode(b"rekey").decode(),
        chain_index=0,
        sent_at=100,
    )

    async def _get_keys(_peer_username: str):
        return SimpleNamespace(
            identity_pub_b64=base64.b64encode(original_identity).decode(),
            dh_pub_b64=base64.b64encode(b"b" * 32).decode(),
            key_sig_b64=base64.b64encode(b"bad-signature").decode(),
            user_id="bob-id",
            username="bob",
            uploaded_at=123,
        )

    monkeypatch.setattr(app._runtime.client, "get_keys", _get_keys)
    monkeypatch.setattr(app_module, "decrypt_envelope", lambda **_kwargs: "hello")

    async def _save_message(**_kwargs) -> None:
        return None

    async def _send_delivery_ack(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(app_module, "save_message", _save_message)
    monkeypatch.setattr(app, "_send_delivery_ack", _send_delivery_ack)

    async def _upsert_conversation(**_kwargs) -> None:
        return None

    async def _increment_unread(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(app_module, "upsert_conversation", _upsert_conversation)
    monkeypatch.setattr(app_module, "increment_unread", _increment_unread)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._handle_incoming_message(envelope.model_dump())

    assert session.identity_key_cache.get("bob-id") == original_identity
    assert warning_events


@pytest.mark.asyncio
async def test_incoming_bootstrap_rejects_mismatched_peer_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warning_events: list[tuple[tuple, dict]] = []
    saved_messages: list[dict[str, object]] = []
    app._user_id = "alice-id"
    app._runtime.local_keys = _as_any(SimpleNamespace(identity_kp=object(), dh_kp=object()))
    app._runtime.client = _as_any(SimpleNamespace(get_keys=None))
    app._peer_usernames["bob-id"] = "bob"
    app._screen_stack.append(_FakeLoginScreen())  # type: ignore[attr-defined]

    envelope = MessageEnvelope(
        id="msg-bootstrap-fail",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        eph_pub_b64=base64.b64encode(b"peer-eph").decode(),
        conv_dh_pub_b64=base64.b64encode(b"peer-conv").decode(),
        chain_index=0,
        sent_at=100,
    )
    peer_identity = IdentityKeypair.generate()
    peer_dh = DHKeypair.generate()

    async def _get_keys(_peer_username: str):
        return SimpleNamespace(
            identity_pub_b64=base64.b64encode(peer_identity.public_bytes()).decode(),
            dh_pub_b64=base64.b64encode(peer_dh.public_bytes()).decode(),
            key_sig_b64=base64.b64encode(make_key_signature(peer_identity, peer_dh)).decode(),
            user_id="carol-id",
            username="carol",
            uploaded_at=123,
        )

    async def _save_message(**kwargs) -> None:
        saved_messages.append(kwargs)

    monkeypatch.setattr(app._runtime.client, "get_keys", _get_keys)
    monkeypatch.setattr(app_module, "save_message", _save_message)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._handle_incoming_message(envelope.model_dump())

    assert "conv-1" not in app._runtime.sessions
    assert saved_messages == []
    assert warning_events
    assert warning_events[0][0][0] == "incoming_peer_bundle_rejected"


@pytest.mark.asyncio
async def test_incoming_rekey_refresh_rejects_mismatched_peer_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warning_events: list[tuple[tuple, dict]] = []
    original_identity = b"a" * 32
    cache = IdentityKeyCache(store={"bob-id": original_identity})
    cache.mark_verified("bob-id", original_identity)
    session = SimpleNamespace(
        session_key=SimpleNamespace(peer_id="bob-id"),
        recv_chain=object(),
        replay_protector=object(),
        identity_key_cache=cache,
    )
    app._runtime.sessions["conv-1"] = cast(Any, session)
    app._user_id = "alice-id"
    app._runtime.client = _as_any(SimpleNamespace(get_keys=None))
    app._peer_usernames["bob-id"] = "bob"
    app._screen_stack.append(_FakeLoginScreen())  # type: ignore[attr-defined]

    envelope = MessageEnvelope(
        id="msg-1",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        eph_pub_b64=base64.b64encode(b"rekey").decode(),
        chain_index=0,
        sent_at=100,
    )
    peer_identity = IdentityKeypair.generate()
    peer_dh = DHKeypair.generate()

    async def _get_keys(_peer_username: str):
        return SimpleNamespace(
            identity_pub_b64=base64.b64encode(peer_identity.public_bytes()).decode(),
            dh_pub_b64=base64.b64encode(peer_dh.public_bytes()).decode(),
            key_sig_b64=base64.b64encode(make_key_signature(peer_identity, peer_dh)).decode(),
            user_id="carol-id",
            username="carol",
            uploaded_at=123,
        )

    monkeypatch.setattr(app._runtime.client, "get_keys", _get_keys)
    monkeypatch.setattr(app_module, "decrypt_envelope", lambda **_kwargs: "hello")

    async def _save_message(**_kwargs) -> None:
        return None

    async def _send_delivery_ack(*_args, **_kwargs) -> None:
        return None

    async def _upsert_conversation(**_kwargs) -> None:
        return None

    async def _increment_unread(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(app_module, "save_message", _save_message)
    monkeypatch.setattr(app, "_send_delivery_ack", _send_delivery_ack)
    monkeypatch.setattr(app_module, "upsert_conversation", _upsert_conversation)
    monkeypatch.setattr(app_module, "increment_unread", _increment_unread)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._handle_incoming_message(envelope.model_dump())

    assert session.identity_key_cache.get("bob-id") == original_identity
    assert warning_events
    assert warning_events[0][0][0] == "key_bundle_refresh_rejected"


@pytest.mark.asyncio
async def test_incoming_message_security_reject_stops_before_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warning_events: list[tuple[tuple, dict]] = []
    app._user_id = "alice-id"
    app._runtime.client = _as_any(SimpleNamespace())
    app._peer_usernames["bob-id"] = "bob"
    app._screen_stack.append(_FakeLoginScreen())  # type: ignore[attr-defined]

    envelope = MessageEnvelope(
        id="msg-security-reject",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        chain_index=0,
        sent_at=100,
    )
    session = SimpleNamespace(
        session_key=SimpleNamespace(peer_id="bob-id"),
        recv_chain=object(),
        replay_protector=object(),
        identity_key_cache=IdentityKeyCache(),
    )
    app._runtime.sessions["conv-1"] = cast(Any, session)

    monkeypatch.setattr(app_module, "decrypt_envelope", _raise_local_storage_security_error)
    monkeypatch.setattr(app_module, "save_message", _fail_if_called_save_message)
    monkeypatch.setattr(app, "_send_delivery_ack", _fail_if_called_send_ack)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._handle_incoming_message(envelope.model_dump())

    assert warning_events
    assert warning_events[0][0][0] == "incoming_message_rejected"


@pytest.mark.asyncio
async def test_incoming_message_malformed_stops_before_persist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warning_events: list[tuple[tuple, dict]] = []
    app._user_id = "alice-id"
    app._runtime.client = _as_any(SimpleNamespace())
    app._peer_usernames["bob-id"] = "bob"
    app._screen_stack.append(_FakeLoginScreen())  # type: ignore[attr-defined]

    envelope = MessageEnvelope(
        id="msg-malformed",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        chain_index=0,
        sent_at=100,
    )
    session = SimpleNamespace(
        session_key=SimpleNamespace(peer_id="bob-id"),
        recv_chain=object(),
        replay_protector=object(),
        identity_key_cache=IdentityKeyCache(),
    )
    app._runtime.sessions["conv-1"] = cast(Any, session)

    monkeypatch.setattr(app_module, "decrypt_envelope", _raise_malformed_incoming_message)
    monkeypatch.setattr(app_module, "save_message", _fail_if_called_save_message)
    monkeypatch.setattr(app, "_send_delivery_ack", _fail_if_called_send_ack)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._handle_incoming_message(envelope.model_dump())

    assert warning_events
    assert warning_events[0][0][0] == "incoming_message_malformed"


@pytest.mark.asyncio
async def test_incoming_message_invalid_payload_logs_and_returns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warning_events: list[tuple[tuple, dict]] = []

    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._handle_incoming_message({})

    assert warning_events
    assert warning_events[0][0][0] == "incoming_message_invalid"


@pytest.mark.asyncio
async def test_incoming_message_returns_quietly_without_runtime_client(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warning_events: list[tuple[tuple, dict]] = []

    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warning_events.append((args, kwargs)),
    )

    await app._handle_incoming_message(
        {
            "id": "msg-1",
            "sender_id": "bob-id",
            "recipient_id": "alice-id",
            "conversation_id": "conv-1",
            "counter": 0,
            "nonce_b64": base64.b64encode(b"0" * 12).decode(),
            "ciphertext_b64": base64.b64encode(b"cipher").decode(),
            "sent_at": 100,
        }
    )

    assert warning_events == []


def test_invalid_peer_bundle_log_key_uses_bounded_prefix_and_length() -> None:
    app = IMApp("https://example.test", "alice")
    bundle_a = SimpleNamespace(
        identity_pub_b64="A" * 128 + "tail-a",
        dh_pub_b64="B" * 128 + "tail-a",
        key_sig_b64="C" * 128 + "tail-a",
    )
    bundle_b = SimpleNamespace(
        identity_pub_b64="A" * 128 + "tail-b",
        dh_pub_b64="B" * 128 + "tail-b",
        key_sig_b64="C" * 128 + "tail-b",
    )
    bundle_c = SimpleNamespace(
        identity_pub_b64="A" * 127,
        dh_pub_b64="B" * 127,
        key_sig_b64="C" * 127,
    )

    assert app._invalid_peer_bundle_log_key(
        peer_id="bob-id", bundle=bundle_a
    ) == app._invalid_peer_bundle_log_key(peer_id="bob-id", bundle=bundle_b)
    assert app._invalid_peer_bundle_log_key(
        peer_id="bob-id", bundle=bundle_a
    ) != app._invalid_peer_bundle_log_key(peer_id="bob-id", bundle=bundle_c)


def test_should_log_invalid_peer_bundle_evicts_oldest_entry() -> None:
    app = IMApp("https://example.test", "alice")
    keys = [f"key-{index}" for index in range(257)]

    for key in keys:
        assert app._should_log_invalid_peer_bundle(key) is True

    assert len(app._invalid_peer_bundle_log_keys) == 256
    assert "key-0" not in app._invalid_peer_bundle_log_keys
    assert "key-256" in app._invalid_peer_bundle_log_keys
    assert app._should_log_invalid_peer_bundle("key-1") is False


@pytest.mark.asyncio
async def test_security_ui_paths_do_not_silently_swallow(monkeypatch: pytest.MonkeyPatch) -> None:
    app = IMApp("https://example.test", "alice")
    app._runtime.client = _as_any(SimpleNamespace(send_message=None))
    app._user_id = "alice"
    warnings: list[tuple[tuple, dict]] = []

    async def _raise_get_messages(*_args, **_kwargs):
        raise LocalStorageSecurityError("history unavailable")

    async def _send_message(_envelope) -> None:
        return None

    async def _ensure_session(*_args, **_kwargs):
        return SimpleNamespace(send_chain=object())

    async def _raise_save_message(**_kwargs) -> None:
        raise LocalStorageSecurityError("key unavailable")

    monkeypatch.setattr("client.state.store.get_messages", _raise_get_messages)
    monkeypatch.setattr(app._runtime.client, "send_message", _send_message)
    monkeypatch.setattr(app, "_ensure_session", _ensure_session)
    monkeypatch.setattr(
        app_module,
        "build_and_encrypt",
        lambda **_kwargs: SimpleNamespace(id="msg-1", eph_pub_b64=None, conv_dh_pub_b64=None),
    )
    monkeypatch.setattr(app_module, "save_message", _raise_save_message)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warnings.append((args, kwargs)),
    )

    history_result = await app.load_chat_history_state("conv-1")
    send_result = await app.send_message_state(
        conversation_id="conv-1",
        peer_id="bob",
        plaintext="hello",
    )

    assert warnings
    assert history_result.state.primary_banner is not None
    assert send_result.state.primary_banner is not None
    assert history_result.messages == ()
    assert send_result.state.kind == "blocked"


@pytest.mark.asyncio
async def test_handle_ack_ignores_missing_message_id(monkeypatch: pytest.MonkeyPatch) -> None:
    updates: list[tuple[str, str]] = []

    async def _update_delivery_status(message_id: str, status: str) -> None:
        updates.append((message_id, status))

    monkeypatch.setattr(app_module, "update_delivery_status", _update_delivery_status)

    app = IMApp("https://example.test", "alice")
    await app._handle_ack({})

    assert updates == []


@pytest.mark.asyncio
async def test_handle_ack_marks_message_delivered(monkeypatch: pytest.MonkeyPatch) -> None:
    updates: list[tuple[str, str]] = []

    async def _update_delivery_status(message_id: str, status: str) -> None:
        updates.append((message_id, status))

    monkeypatch.setattr(app_module, "update_delivery_status", _update_delivery_status)

    app = IMApp("https://example.test", "alice")
    await app._handle_ack({"message_id": "msg-1"})

    assert updates == [("msg-1", "delivered")]


@pytest.mark.asyncio
async def test_incoming_projection_updates_active_chat(monkeypatch: pytest.MonkeyPatch) -> None:
    app = IMApp("https://example.test", "alice")
    app._user_id = "alice-id"
    app._runtime.client = _as_any(SimpleNamespace())
    app._peer_usernames["bob-id"] = "bob"
    chat = ChatScreen("conv-1", "bob-id", "bob", "alice-id")
    app._screen_stack.append(chat)  # type: ignore[attr-defined]
    added: list[tuple[tuple[object, ...], dict[str, object]]] = []
    send_results: list[SendResult] = []

    envelope = MessageEnvelope(
        id="msg-1",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        chain_index=0,
        sent_at=100,
    )

    monkeypatch.setattr(app_module.MessageEnvelope, "model_validate", lambda _payload: envelope)
    monkeypatch.setattr(
        app_module,
        "process_incoming_message",
        lambda **_kwargs: _async_value(
            IncomingMessagePipelineResult(
                envelope=envelope,
                plaintext="hello",
                projection=IncomingMessageApplied(
                    delivered_to_active_chat=True,
                    key_changed=True,
                ),
            )
        ),
    )
    monkeypatch.setattr(chat, "add_message", lambda *args, **kwargs: added.append((args, kwargs)))
    monkeypatch.setattr(chat, "apply_send_result", lambda result: send_results.append(result))
    monkeypatch.setattr(app, "_send_delivery_ack", lambda *_args, **_kwargs: _async_noop())

    session = SimpleNamespace(
        session_key=SimpleNamespace(peer_id="bob-id"),
        recv_chain=object(),
        replay_protector=object(),
        identity_key_cache=IdentityKeyCache(),
    )
    app._runtime.sessions["conv-1"] = cast(Any, session)

    await app._handle_incoming_message({"id": "msg-1"})

    assert added == [(("bob-id", "hello", 100, "delivered", None), {"is_mine": False})]
    assert send_results
    assert send_results[0].state.primary_banner is not None
    assert send_results[0].state.primary_banner.code == "key_changed"


@pytest.mark.asyncio
async def test_incoming_projection_refreshes_conversation_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._user_id = "alice-id"
    app._runtime.client = _as_any(SimpleNamespace())
    app._peer_usernames["bob-id"] = "bob"
    app._screen_stack.append(_FakeLoginScreen())  # type: ignore[attr-defined]
    conversation_screen = ConversationListScreen("alice")
    refreshed: list[tuple[tuple[object, ...], dict[str, object]]] = []
    app._screen_stack.append(conversation_screen)  # type: ignore[attr-defined]

    envelope = MessageEnvelope(
        id="msg-1",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        chain_index=0,
        sent_at=100,
    )
    banner = UIBanner(
        code="trust_unverified",
        severity="warning",
        title="verify",
        message="verify",
    )

    monkeypatch.setattr(app_module.MessageEnvelope, "model_validate", lambda _payload: envelope)
    monkeypatch.setattr(
        app_module,
        "process_incoming_message",
        lambda **_kwargs: _async_value(
            IncomingMessagePipelineResult(
                envelope=envelope,
                plaintext="hello",
                projection=IncomingMessageApplied(
                    delivered_to_active_chat=False,
                    key_changed=False,
                    refresh=ConversationRefreshProjection(
                        conversation_id="conv-1",
                        unread_count=3,
                        requires_action=True,
                        primary_banner=banner,
                    ),
                ),
            ),
        ),
    )
    monkeypatch.setattr(
        conversation_screen,
        "refresh_conversation",
        lambda *args, **kwargs: refreshed.append((args, kwargs)),
    )
    monkeypatch.setattr(app, "_send_delivery_ack", lambda *_args, **_kwargs: _async_noop())

    session = SimpleNamespace(
        session_key=SimpleNamespace(peer_id="bob-id"),
        recv_chain=object(),
        replay_protector=object(),
        identity_key_cache=IdentityKeyCache(),
    )
    app._runtime.sessions["conv-1"] = cast(Any, session)

    await app._handle_incoming_message({"id": "msg-1"})

    assert refreshed == [
        (
            ("conv-1", 3),
            {"requires_action": True, "primary_banner": banner},
        )
    ]


@pytest.mark.asyncio
async def test_chat_send_handler_applies_projection_and_appends_message(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._user_id = "alice-id"
    chat = ChatScreen("conv-1", "bob-id", "bob", "alice-id")
    app._screen_stack.append(chat)  # type: ignore[attr-defined]
    send_results: list[SendResult] = []
    added: list[tuple[tuple[object, ...], dict[str, object]]] = []

    monkeypatch.setattr(
        app_module,
        "process_outgoing_message",
        lambda **_kwargs: _async_value(
            OutgoingMessageProjection(
                result=SendResult(ok=True, sent_at=123, state=UIScreenState(kind="ok")),
                append_to_chat=True,
                author_id="alice-id",
                plaintext="hello",
                sent_at=123,
                ttl_seconds=30,
            )
        ),
    )
    monkeypatch.setattr(chat, "apply_send_result", lambda result: send_results.append(result))
    monkeypatch.setattr(chat, "add_message", lambda *args, **kwargs: added.append((args, kwargs)))

    await app.on_chat_screen_send_message(SimpleNamespace(text="hello"))

    assert send_results == [SendResult(ok=True, sent_at=123, state=UIScreenState(kind="ok"))]
    assert added == [(("alice-id", "hello", 123, "sent", 30), {"is_mine": True})]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc_factory", "expected_error"),
    [
        (
            lambda: _imclient_error(409, "Still pending"),
            "Still pending",
        ),
        (
            lambda: httpx.ConnectError("offline"),
            "Cannot reach server. Pending requests unavailable.",
        ),
    ],
)
async def test_friends_pending_load_failure_is_shown(
    monkeypatch: pytest.MonkeyPatch,
    exc_factory,
    expected_error: str,
) -> None:
    app = IMApp("https://example.test", "alice")
    screen = _FakeFriendsScreen()
    app._screen_stack.append(screen)  # type: ignore[attr-defined]

    async def _raise_pending(*_args, **_kwargs):
        raise exc_factory()

    app._runtime.client = _as_any(
        SimpleNamespace(
            list_pending_requests=_raise_pending,
        )
    )

    await app.on_friends_screen__load_pending(SimpleNamespace())

    assert screen.pending_payloads == []
    assert screen.error == expected_error


@pytest.mark.asyncio
async def test_friends_pending_load_ignores_screen_change_after_await(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    friends_screen = _FakeFriendsScreen()
    app._screen_stack.append(friends_screen)  # type: ignore[attr-defined]

    async def _load_pending(_context) -> PendingRequestsLoaded:
        app._screen_stack.append(_FakeLoginScreen())  # type: ignore[attr-defined]
        return PendingRequestsLoaded(requests=[{"id": "r1", "sender_name": "bob"}])

    monkeypatch.setattr(app_module, "execute_load_pending_requests", _load_pending)
    app._runtime.client = _as_any(SimpleNamespace())

    await app.on_friends_screen__load_pending(SimpleNamespace())

    assert friends_screen.pending_payloads == []
    assert friends_screen.error == ""
    assert friends_screen.status == ""


@pytest.mark.asyncio
async def test_friends_pending_load_propagates_unexpected_screen_contract_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")

    class _BrokenFriendsScreen(_FakeFriendsScreen):
        def populate_pending(self, requests: list[dict]) -> None:
            raise RuntimeError("broken friends screen")

    screen = _BrokenFriendsScreen()
    app._screen_stack.append(screen)  # type: ignore[attr-defined]

    async def _load_pending(_context) -> PendingRequestsLoaded:
        return PendingRequestsLoaded(requests=[{"id": "r1", "sender_name": "bob"}])

    monkeypatch.setattr(app_module, "execute_load_pending_requests", _load_pending)
    app._runtime.client = _as_any(SimpleNamespace())

    with pytest.raises(RuntimeError, match="broken friends screen"):
        await app.on_friends_screen__load_pending(SimpleNamespace())


async def test_register_request_logs_and_returns_on_expected_error_widget_miss(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warnings: list[tuple[tuple, dict]] = []
    screen = _FakeRegisterScreen(query_error=NoMatches("missing #error"))
    app._screen_stack.append(screen)  # type: ignore[attr-defined]

    async def _register_account(**_kwargs) -> app_module.RegistrationFailed:
        return app_module.RegistrationFailed(message="Registration failed: Still pending")

    monkeypatch.setattr(app_module, "register_account", _register_account)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warnings.append((args, kwargs)),
    )

    await app.on_register_screen_register_request(
        SimpleNamespace(username="alice", password=TEST_ACCOUNT_PASSWORD)
    )

    assert screen.error.value == ""
    assert any(args and args[0] == "register_error_render_failed" for args, _ in warnings)


@pytest.mark.asyncio
async def test_register_request_propagates_unexpected_error_widget_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    screen = _FakeRegisterScreen(query_error=RuntimeError("boom"))
    app._screen_stack.append(screen)  # type: ignore[attr-defined]

    async def _register_account(**_kwargs) -> app_module.RegistrationFailed:
        return app_module.RegistrationFailed(message="Registration failed: Still pending")

    monkeypatch.setattr(app_module, "register_account", _register_account)

    with pytest.raises(RuntimeError, match="boom"):
        await app.on_register_screen_register_request(
            SimpleNamespace(username="alice", password=TEST_ACCOUNT_PASSWORD)
        )


@pytest.mark.asyncio
async def test_register_request_propagates_unexpected_register_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    screen = _FakeRegisterScreen()
    app._screen_stack.append(screen)  # type: ignore[attr-defined]

    async def _register_account(**_kwargs) -> object:
        raise RuntimeError("unexpected register bug")

    monkeypatch.setattr(app_module, "register_account", _register_account)

    with pytest.raises(RuntimeError, match="unexpected register bug"):
        await app.on_register_screen_register_request(
            SimpleNamespace(username="alice", password=TEST_ACCOUNT_PASSWORD)
        )

    assert screen.error.value == ""


async def test_logout_propagates_unexpected_client_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    exited: list[tuple[object, ...]] = []
    popped: list[bool] = []

    async def _raise_logout() -> None:
        raise ValueError("unexpected bug")

    async def _noop_aexit(*_args) -> None:
        exited.append(_args)
        return None

    app._runtime.client = _as_any(SimpleNamespace(logout=_raise_logout, __aexit__=_noop_aexit))
    monkeypatch.setattr(app, "pop_screen", lambda: popped.append(True))

    with pytest.raises(ValueError, match="unexpected bug"):
        await app.on_conversation_list_screen_logout(ConversationListScreen.Logout())

    assert exited == [(None, None, None)]
    assert app._runtime.client is None
    assert popped == []


def test_banner_priority_prefers_key_changed() -> None:
    app = IMApp("https://example.test", "alice")
    network = UIBanner(
        code="network_unavailable",
        severity="warning",
        title="Offline",
        message="Server is unreachable.",
    )
    key_changed = UIBanner(
        code="key_changed",
        severity="error",
        title="Identity key changed",
        message="Re-verify this contact before trusting new messages.",
        persistent=True,
        dismissible=False,
    )

    state = app.build_screen_state("blocked", network, key_changed, disabled_actions=("send",))

    assert state.primary_banner == key_changed
    assert state.banners == (key_changed, network)
    assert state.disabled_actions == ("send",)


def test_key_changed_blocks_send_and_keeps_draft(monkeypatch: pytest.MonkeyPatch) -> None:
    warning = _FakeStatic()
    send_button = _FakeButton("btn_send")

    class _FakeInput:
        def __init__(self, value: str) -> None:
            self.value = value

    fake_input = _FakeInput("hello")
    chat = ChatScreen("conv-1", "bob", "bob", "alice")
    widgets = {"#warning": warning, "#msg_input": fake_input, "#btn_send": send_button}
    monkeypatch.setattr(chat, "query_one", lambda selector, *_args, **_kwargs: widgets[selector])

    result = SendResult(
        ok=False,
        state=UIScreenState(
            kind="blocked",
            disabled_actions=("send",),
            primary_banner=UIBanner(
                code="key_changed",
                severity="error",
                title="Identity key changed",
                message="Verify the fingerprint before trusting new messages.",
                persistent=True,
                dismissible=False,
            ),
        ),
    )

    chat.apply_send_result(result)

    assert send_button.disabled is True
    assert fake_input.value == "hello"
    assert "Identity key changed" in warning.value


def test_key_changed_trust_state_builds_blocked_chat_state() -> None:
    app = IMApp("https://example.test", "alice")
    state = app.build_screen_state("blocked", app_module.KEY_CHANGED_BANNER)

    assert state.kind == "blocked"
    assert state.disabled_actions == ("send",)


def test_chat_send_does_not_clear_draft_before_result(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeInput:
        def __init__(self, value: str) -> None:
            self.value = value

    posted: list[object] = []
    fake_input = _FakeInput("hello")
    chat = ChatScreen("conv-1", "bob", "bob", "alice")

    monkeypatch.setattr(chat, "query_one", lambda selector, *_args, **_kwargs: fake_input)
    monkeypatch.setattr(chat, "post_message", lambda message: posted.append(message))

    chat._send()

    assert fake_input.value == "hello"
    assert len(posted) == 1


def test_chat_apply_send_result_clears_draft_on_success(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeInput:
        def __init__(self, value: str) -> None:
            self.value = value

    warning = _FakeStatic()
    send_button = _FakeButton("btn_send")
    fake_input = _FakeInput("hello")
    chat = ChatScreen("conv-1", "bob", "bob", "alice")
    widgets = {"#warning": warning, "#msg_input": fake_input, "#btn_send": send_button}
    monkeypatch.setattr(chat, "query_one", lambda selector, *_args, **_kwargs: widgets[selector])

    result = SendResult(ok=True, state=UIScreenState(kind="ok"))
    chat.apply_send_result(result)

    assert fake_input.value == ""
    assert send_button.disabled is False


def test_chat_apply_send_result_disables_send_when_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeInput:
        def __init__(self, value: str) -> None:
            self.value = value

    warning = _FakeStatic()
    send_button = _FakeButton("btn_send")
    fake_input = _FakeInput("hello")
    chat = ChatScreen("conv-1", "bob", "bob", "alice")
    widgets = {"#warning": warning, "#msg_input": fake_input, "#btn_send": send_button}
    monkeypatch.setattr(chat, "query_one", lambda selector, *_args, **_kwargs: widgets[selector])

    result = SendResult(
        ok=False,
        state=UIScreenState(
            kind="blocked",
            disabled_actions=("send",),
            primary_banner=UIBanner(
                code="local_storage_unavailable",
                severity="error",
                title="Secure storage unavailable",
                message="Local secure storage is unavailable. Message was not sent.",
                persistent=True,
                dismissible=False,
            ),
        ),
    )
    chat.apply_send_result(result)

    assert fake_input.value == "hello"
    assert send_button.disabled is True
    assert "Secure storage unavailable" in warning.value


def test_chat_render_empty_history_shows_placeholder(monkeypatch: pytest.MonkeyPatch) -> None:
    warning = _FakeStatic()
    messages = _FakeListView()
    send_button = _FakeButton("btn_send")
    chat = ChatScreen("conv-1", "bob", "bob", "alice")
    widgets = {"#warning": warning, "#messages": messages, "#btn_send": send_button}
    monkeypatch.setattr(chat, "query_one", lambda selector, *_args, **_kwargs: widgets[selector])

    chat.render_history_result(ChatHistoryResult(state=UIScreenState(kind="empty"), messages=()))

    assert len(messages.items) == 1
    assert warning.value == ""
    assert send_button.disabled is False


def test_chat_render_degraded_history_keeps_banner_and_placeholder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warning = _FakeStatic()
    messages = _FakeListView()
    send_button = _FakeButton("btn_send")
    chat = ChatScreen("conv-1", "bob", "bob", "alice")
    widgets = {"#warning": warning, "#messages": messages, "#btn_send": send_button}
    monkeypatch.setattr(chat, "query_one", lambda selector, *_args, **_kwargs: widgets[selector])

    chat.render_history_result(
        ChatHistoryResult(
            state=UIScreenState(
                kind="degraded",
                primary_banner=UIBanner(
                    code="local_history_unavailable",
                    severity="warning",
                    title="Local history unavailable",
                    message="Local chat history is unavailable on this device.",
                ),
            ),
            messages=(),
        )
    )

    assert len(messages.items) == 1
    assert "Local history unavailable" in warning.value


def test_settings_shows_verified_state(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SettingsScreen("conv-1", "bob")
    widgets = _patch_settings_widgets(monkeypatch, settings)

    settings.set_trust_view_model(
        TrustViewModel(
            fingerprint="fp",
            verified=True,
            key_changed=False,
            requires_action=False,
            last_verified_at=None,
        )
    )

    assert widgets["#fingerprint"].value == "fp"
    assert widgets["#trust_badge"].value == "Verified"
    assert widgets["#trust_state"].value == "Key stable"
    assert (
        widgets["#trust_hint"].value
        == "This contact is verified. Compare fingerprints again after any key change."
    )
    assert widgets["#action_hint"].value == "No action required."


def test_settings_shows_key_changed_state(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SettingsScreen("conv-1", "bob")
    widgets = _patch_settings_widgets(monkeypatch, settings)

    settings.set_trust_view_model(
        TrustViewModel(
            fingerprint="fp",
            verified=True,
            key_changed=True,
            requires_action=True,
            last_verified_at=None,
            banner=UIBanner(
                code="key_changed",
                severity="error",
                title="Identity key changed",
                message="verify again",
                persistent=True,
                dismissible=False,
            ),
        )
    )

    assert widgets["#trust_badge"].value == "Action required"
    assert widgets["#trust_state"].value == "Verified · Key changed"
    assert widgets["#trust_hint"].value == "verify again"
    assert widgets["#action_hint"].value == "Re-verify this contact before trusting new messages."


def test_conversation_item_renders_security_indicator() -> None:
    item = ConversationItem(
        ConversationSummaryViewModel(
            conv_id="conv-1",
            peer_id="bob-id",
            peer_username="bob",
            unread_count=2,
            requires_action=True,
        )
    )

    assert item.render_primary_line() == "bob"
    assert item.render_status_line() == "Security review required  •  2 unread"


def test_conversation_item_keeps_unread_and_security_as_separate_cues() -> None:
    item = ConversationItem(
        ConversationSummaryViewModel(
            conv_id="conv-1",
            peer_id="bob-id",
            peer_username="bob",
            unread_count=3,
            requires_action=True,
            primary_banner=UIBanner(
                code="key_changed",
                severity="error",
                title="Identity key changed",
                message="Verify this contact again.",
                persistent=True,
                dismissible=False,
            ),
        )
    )

    assert item.render_status_line() == "Security review required  •  3 unread"
    assert item.render_secondary_line() == "Identity key changed"


def test_conversation_item_renders_unread_without_warning() -> None:
    item = ConversationItem(
        ConversationSummaryViewModel(
            conv_id="conv-2",
            peer_id="alice-id",
            peer_username="alice",
            unread_count=1,
            requires_action=False,
        )
    )

    assert item.render_status_line() == "1 unread"
    assert item.render_secondary_line() == "No security actions pending"


def test_conversation_summary_refresh_updates_banner_and_secondary_text_together() -> None:
    screen = ConversationListScreen("alice")
    item = ConversationItem(
        ConversationSummaryViewModel(
            conv_id="conv-2",
            peer_id="alice-id",
            peer_username="alice",
            unread_count=0,
            requires_action=False,
        )
    )
    name = _FakeStatic()
    status = _FakeStatic()
    detail = _FakeStatic()
    item.query_one = lambda selector, *_args, **_kwargs: {
        ".conversation_name": name,
        ".conversation_status": status,
        ".conversation_detail": detail,
    }[selector]  # type: ignore[method-assign]
    screen._items = {"conv-2": item}

    screen.refresh_conversation(
        "conv-2",
        0,
        requires_action=True,
        primary_banner=UIBanner(
            code="key_changed",
            severity="error",
            title="Identity key changed",
            message="Verify again.",
            persistent=True,
            dismissible=False,
        ),
    )

    assert status.value == "Security review required"
    assert detail.value == "Identity key changed"


def test_conversation_list_summary_reports_counts() -> None:
    screen = ConversationListScreen("alice")
    conversations = [
        ConversationSummaryViewModel(
            conv_id="conv-1",
            peer_id="bob-id",
            peer_username="bob",
            unread_count=3,
            requires_action=False,
        ),
        ConversationSummaryViewModel(
            conv_id="conv-2",
            peer_id="carol-id",
            peer_username="carol",
            unread_count=0,
            requires_action=True,
        ),
    ]

    assert (
        screen.render_summary_line(conversations)
        == "2 conversations  ·  3 unread  ·  1 needs review"
    )


def test_conversation_list_summary_keeps_unread_label_consistent() -> None:
    screen = ConversationListScreen("alice")
    conversations = [
        ConversationSummaryViewModel(
            conv_id="conv-1",
            peer_id="bob-id",
            peer_username="bob",
            unread_count=1,
            requires_action=False,
        )
    ]

    assert (
        screen.render_summary_line(conversations)
        == "1 conversation  ·  1 unread  ·  0 needs review"
    )


def test_conversation_list_empty_state_guides_next_step() -> None:
    screen = ConversationListScreen("alice")

    assert (
        screen.render_empty_state()
        == "No conversations yet.\nAccepted friends will appear here immediately."
    )


def test_friends_screen_pending_summary_reports_count() -> None:
    screen = FriendsScreen()
    requests = [
        {"id": "req-1", "sender_name": "bob"},
        {"id": "req-2", "sender_name": "carol"},
    ]

    assert (
        screen.render_pending_summary(requests)
        == "2 incoming requests  ·  respond to start chatting"
    )


def test_friends_screen_empty_state_guides_sending_request() -> None:
    screen = FriendsScreen()

    assert (
        screen.render_empty_state()
        == "No pending requests.\nSend an invite below to start a secure conversation."
    )


def test_friends_screen_populate_pending_updates_summary_and_empty_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    screen = FriendsScreen()
    pending_list = _FakeListView()
    pending_summary = _FakeStatic()
    empty_state = _FakeStatic()
    widgets = {
        "#pending_list": pending_list,
        "#pending_summary": pending_summary,
        "#pending_empty": empty_state,
    }
    monkeypatch.setattr(screen, "query_one", lambda selector, *_args, **_kwargs: widgets[selector])

    screen.populate_pending([])
    assert pending_summary.value == "No incoming requests right now"
    assert (
        empty_state.value
        == "No pending requests.\nSend an invite below to start a secure conversation."
    )
    assert pending_list.items == []

    screen.populate_pending([{"id": "req-1", "sender_name": "bob"}])
    assert pending_summary.value == "1 incoming request  ·  respond to start chatting"
    assert empty_state.value == ""
    assert len(pending_list.items) == 1


def test_verified_warning_persists_until_reverified() -> None:
    cache = IdentityKeyCache()
    pub1 = b"a" * 32
    pub2 = b"b" * 32

    cache.check_and_update("bob", pub1)
    cache.mark_verified("bob", pub1)
    with pytest.raises(KeyChangeWarning):
        cache.check_and_update("bob", pub2)

    restored = IdentityKeyCache.from_dict(_identity_cache_raw(cache.as_dict()))
    trust = restored.get_trust_state("bob")
    assert trust is not None
    assert trust.verified is True
    assert trust.key_changed is True

    restored.mark_verified("bob", pub2)
    reverified = IdentityKeyCache.from_dict(
        _identity_cache_raw(restored.as_dict())
    ).get_trust_state("bob")
    assert reverified is not None
    assert reverified.verified is True
    assert reverified.key_changed is False


def test_settings_verify_does_not_optimistically_update_trust(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = SettingsScreen("conv-1", "bob")
    widgets = _patch_settings_widgets(monkeypatch, settings)
    posted: list[object] = []

    monkeypatch.setattr(settings, "post_message", lambda message: posted.append(message))
    settings.set_trust_view_model(
        TrustViewModel(
            fingerprint="fp",
            verified=False,
            key_changed=True,
            requires_action=True,
            last_verified_at=None,
        )
    )

    settings.on_button_pressed(_as_any(SimpleNamespace(button=_FakeButton("btn_verify"))))

    assert widgets["#trust_badge"].value == "Action required"
    assert widgets["#trust_state"].value == "Not verified · Key changed"
    assert widgets["#action_hint"].value == "Re-verify this contact before trusting new messages."
    assert widgets["#status"].value == "Verification requested."
    assert len(posted) == 1


@pytest.mark.asyncio
async def test_friend_accept_server_error_is_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    app = IMApp("https://example.test", "alice")
    screen = _FakeFriendsScreen()
    app._screen_stack.append(screen)  # type: ignore[attr-defined]

    async def _raise_handle(*_args, **_kwargs):
        raise _imclient_error(409, "Already handled")

    app._runtime.client = _as_any(
        SimpleNamespace(
            handle_friend_request=_raise_handle,
            list_pending_requests=None,
        )
    )

    await app.on_friends_screen_accept_request(SimpleNamespace(request_id="req-1"))

    assert screen.error == "Already handled"
    assert screen.pending_payloads == []


@pytest.mark.asyncio
async def test_friend_accept_refreshes_existing_conversation_lists_for_acceptor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    friends = _FakeFriendsScreen()
    conversation_screen = ConversationListScreen("alice")
    app._screen_stack.append(conversation_screen)  # type: ignore[attr-defined]
    app._screen_stack.append(friends)  # type: ignore[attr-defined]
    app._runtime.client = _as_any(
        SimpleNamespace(handle_friend_request=None, list_pending_requests=None)
    )

    async def _execute_handle_friend_request(*_args, **_kwargs):
        return FriendRequestHandled(
            requests=[],
            status_message="Friend request accepted.",
        )

    synced = 0
    populated: list[list[ConversationSummaryViewModel]] = []

    async def _sync_conversations() -> None:
        nonlocal synced
        synced += 1

    async def _get_conversations() -> list[dict[str, object]]:
        return [
            {
                "id": "conv-1",
                "peer_id": "bob-id",
                "peer_username": "bob",
                "last_message_at": 123,
                "unread_count": 0,
            }
        ]

    monkeypatch.setattr(app_module, "execute_handle_friend_request", _execute_handle_friend_request)
    monkeypatch.setattr(app, "_sync_conversations_from_server", _sync_conversations)
    monkeypatch.setattr(app_module, "get_conversations", _get_conversations)
    monkeypatch.setattr(
        ConversationListScreen,
        "populate",
        lambda self, conversations: populated.append(conversations),
    )

    await app.on_friends_screen_accept_request(SimpleNamespace(request_id="req-1"))

    assert friends.status == "Friend request accepted."
    assert synced == 1
    assert app._peer_usernames == {"bob-id": "bob"}
    assert len(populated) == 1
    assert populated[0][0].conv_id == "conv-1"


@pytest.mark.asyncio
async def test_friend_send_request_network_error_is_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    app = IMApp("https://example.test", "alice")
    screen = _FakeFriendsScreen()
    app._screen_stack.append(screen)  # type: ignore[attr-defined]

    async def _raise_send(*_args, **_kwargs):
        raise httpx.ConnectError("offline")

    app._runtime.client = _as_any(SimpleNamespace(send_friend_request=_raise_send))

    await app.on_friends_screen_send_request(SimpleNamespace(username="bob"))

    assert screen.error == "Cannot reach server. Friend request not sent."
    assert screen.status == ""


@pytest.mark.asyncio
async def test_friend_decline_network_error_is_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    app = IMApp("https://example.test", "alice")
    screen = _FakeFriendsScreen()
    app._screen_stack.append(screen)  # type: ignore[attr-defined]

    async def _raise_handle(*_args, **_kwargs):
        raise httpx.ConnectError("offline")

    app._runtime.client = _as_any(
        SimpleNamespace(
            handle_friend_request=_raise_handle,
            list_pending_requests=None,
        )
    )

    await app.on_friends_screen_decline_request(SimpleNamespace(request_id="req-1"))

    assert screen.error == "Cannot reach server. Pending request unchanged."
    assert screen.pending_payloads == []


@pytest.mark.asyncio
async def test_login_blocks_transition_on_initial_websocket_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    login_screen = _FakeLoginScreen()
    app._screen_stack.append(login_screen)  # type: ignore[attr-defined]

    class _FakeClient:
        def __init__(self, *_args, **_kwargs) -> None:
            self.closed = False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args) -> None:
            self.closed = True

        async def login(self, _body) -> None:
            return None

        async def get_keys(self, _username):
            return SimpleNamespace(user_id="alice-id")

        async def connect_ws(self, _on_message) -> None:
            raise IMClientConnectionError("WebSocket authentication failed.")

    monkeypatch.setattr(app_module, "IMClient", _FakeClient)
    monkeypatch.setattr(app_module, "keystore_exists", lambda _username: True)
    monkeypatch.setattr(app_module, "load_keystore", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(app_module, "init_store", lambda *_args, **_kwargs: _async_noop())
    monkeypatch.setattr(app_module, "sweep_expired", lambda *_args, **_kwargs: _async_noop())
    monkeypatch.setattr(app_module, "load_sessions", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(app, "_derive_and_set_storage_key", lambda *_args, **_kwargs: None)

    showed_conversations = False

    async def _show_conversations() -> None:
        nonlocal showed_conversations
        showed_conversations = True

    monkeypatch.setattr(app, "_show_conversations", _show_conversations)

    password = TEST_ACCOUNT_PASSWORD
    await app.on_login_screen_login_success(LoginScreen.LoginSuccess("alice", password, "123456"))

    assert login_screen.error.value == "Login failed: WebSocket authentication failed."
    assert showed_conversations is False
    assert app._runtime.client is None


@pytest.mark.asyncio
async def test_login_waits_for_initial_websocket_startup_before_showing_conversations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    login_screen = _FakeLoginScreen()
    app._screen_stack.append(login_screen)  # type: ignore[attr-defined]
    ready = asyncio.Event()
    fake_client = _as_any(object())

    async def _login_into_runtime(*_args, **_kwargs):
        await ready.wait()
        app._runtime.client = fake_client
        return AuthenticatedSession(
            password=TEST_ACCOUNT_PASSWORD,
            user_id="alice-id",
        )

    monkeypatch.setattr(app_module, "login_into_runtime", _login_into_runtime)

    showed_conversations = False

    async def _show_conversations() -> None:
        nonlocal showed_conversations
        showed_conversations = True

    monkeypatch.setattr(app, "_show_conversations", _show_conversations)

    task = asyncio.create_task(
        app.on_login_screen_login_success(
            LoginScreen.LoginSuccess(
                "alice",
                TEST_ACCOUNT_PASSWORD,
                "123456",
            )
        )
    )
    await asyncio.sleep(0)

    assert task.done() is False
    assert showed_conversations is False

    ready.set()
    await task

    assert showed_conversations is True


def test_rehydrate_outbound_counters_is_idempotent() -> None:
    sessions = {
        "conv-1": SimpleNamespace(next_outbound_counter=3),
        "conv-2": SimpleNamespace(next_outbound_counter=0),
    }
    counters_after_first_apply = IMApp._rehydrate_outbound_counters(cast(Any, sessions))
    counters_after_second_apply = IMApp._rehydrate_outbound_counters(cast(Any, sessions))

    assert counters_after_first_apply == {"conv-1": 3, "conv-2": 0}
    assert counters_after_second_apply == {"conv-1": 3, "conv-2": 0}


@pytest.mark.asyncio
async def test_show_conversations_syncs_server_rows_and_rehydrates_peer_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    synced_rows: list[dict[str, object]] = []
    pushed_screens: list[object] = []
    populated: list[list[ConversationSummaryViewModel]] = []
    app._runtime.client = _as_any(
        SimpleNamespace(
            list_conversations=lambda: _async_value(
                SimpleNamespace(
                    conversations=[
                        SimpleNamespace(
                            id="conv-1",
                            peer_id="bob-id",
                            peer_username="bob",
                            last_message_at=123,
                            unread_count=2,
                        )
                    ]
                )
            )
        )
    )

    async def _upsert_conversation(**kwargs) -> None:
        synced_rows.append(kwargs)

    async def _get_conversations() -> list[dict[str, object]]:
        return [
            {
                "id": "conv-1",
                "peer_id": "bob-id",
                "peer_username": "bob",
                "last_message_at": 123,
                "unread_count": 2,
            }
        ]

    async def _push_screen(screen: object) -> None:
        pushed_screens.append(screen)

    monkeypatch.setattr(app_module, "upsert_conversation", _upsert_conversation)
    monkeypatch.setattr(app_module, "get_conversations", _get_conversations)
    monkeypatch.setattr(app, "push_screen", _push_screen)
    monkeypatch.setattr(
        ConversationListScreen,
        "populate",
        lambda self, conversations: populated.append(conversations),
    )

    await app._show_conversations()

    assert synced_rows == [
        {
            "id": "conv-1",
            "peer_id": "bob-id",
            "peer_username": "bob",
            "last_message_at": 123,
            "unread_count": 2,
        }
    ]
    assert app._peer_usernames == {"bob-id": "bob"}
    assert len(pushed_screens) == 1
    assert len(populated) == 1


@pytest.mark.asyncio
async def test_open_chat_pushes_chat_screen_with_selected_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    app._user_id = "alice-id"
    pushed_screens: list[object] = []

    async def _execute_open_conversation(*_args, **_kwargs) -> app_module.Success:
        return app_module.Success()

    async def _push_screen(screen: object) -> None:
        pushed_screens.append(screen)

    monkeypatch.setattr(app_module, "execute_open_conversation", _execute_open_conversation)
    monkeypatch.setattr(app, "push_screen", _push_screen)

    await app.on_conversation_list_screen_conversation_selected(
        ConversationListScreen.ConversationSelected(
            conv_id="conv-1",
            peer_id="bob-id",
            peer_username="bob",
        )
    )

    assert app._peer_usernames == {"bob-id": "bob"}
    assert len(pushed_screens) == 1
    screen = pushed_screens[0]
    assert isinstance(screen, ChatScreen)
    assert screen.conversation_id == "conv-1"
    assert screen.peer_id == "bob-id"
    assert screen.peer_username == "bob"
    assert screen.my_user_id == "alice-id"


@pytest.mark.asyncio
async def test_open_chat_logs_mark_read_failure_but_still_pushes_chat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    warnings: list[tuple[tuple, dict]] = []
    pushed_screens: list[object] = []

    async def _execute_open_conversation(*_args, **_kwargs) -> ServerFailure:
        return ServerFailure(message="mark read failed")

    async def _push_screen(screen: object) -> None:
        pushed_screens.append(screen)

    monkeypatch.setattr(app_module, "execute_open_conversation", _execute_open_conversation)
    monkeypatch.setattr(app, "push_screen", _push_screen)
    monkeypatch.setattr(
        app_module.log,
        "warning",
        lambda *args, **kwargs: warnings.append((args, kwargs)),
    )

    await app.on_conversation_list_screen_conversation_selected(
        ConversationListScreen.ConversationSelected(
            conv_id="conv-1",
            peer_id="bob-id",
            peer_username="bob",
        )
    )

    assert len(pushed_screens) == 1
    assert warnings
    assert warnings[0][0][0] == "open_conversation_mark_read_failed"
    assert warnings[0][1]["conversation_id"] == "conv-1"
    assert warnings[0][1]["error"] == "mark read failed"


@pytest.mark.asyncio
async def test_friend_request_accept_push_refreshes_existing_conversation_lists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app = IMApp("https://example.test", "alice")
    screen = ConversationListScreen("alice")
    app._screen_stack.append(screen)  # type: ignore[attr-defined]

    synced = 0
    populated: list[list[ConversationSummaryViewModel]] = []

    async def _sync_conversations() -> None:
        nonlocal synced
        synced += 1

    async def _get_conversations() -> list[dict[str, object]]:
        return [
            {
                "id": "conv-1",
                "peer_id": "bob-id",
                "peer_username": "bob",
                "last_message_at": 123,
                "unread_count": 0,
            }
        ]

    monkeypatch.setattr(app, "_sync_conversations_from_server", _sync_conversations)
    monkeypatch.setattr(app_module, "get_conversations", _get_conversations)
    monkeypatch.setattr(
        ConversationListScreen,
        "populate",
        lambda self, conversations: populated.append(conversations),
    )

    await app._on_ws_message(
        {
            "type": "friend_request",
            "payload": {
                "event": FriendRequestStatus.ACCEPTED.value,
                "request_id": "req-1",
                "sender_id": "alice-id",
                "recipient_id": "bob-id",
                "conversation_id": "conv-1",
            },
        }
    )

    assert synced == 1
    assert app._peer_usernames == {"bob-id": "bob"}
    assert len(populated) == 1
    assert len(populated[0]) == 1
    assert populated[0][0].conv_id == "conv-1"


async def _async_value(value: object) -> object:
    return value


async def _async_noop(*_args, **_kwargs) -> None:
    return None


def _raise_local_storage_security_error(**_kwargs: object) -> str:
    raise LocalStorageSecurityError("tampered")


def _raise_malformed_incoming_message(**_kwargs: object) -> str:
    raise ValueError("bad ciphertext")


async def _fail_if_called_save_message(**_kwargs: object) -> None:
    msg = "save_message should not be called"
    raise AssertionError(msg)


async def _fail_if_called_send_ack(*_args: object, **_kwargs: object) -> None:
    msg = "send_delivery_ack should not be called"
    raise AssertionError(msg)
