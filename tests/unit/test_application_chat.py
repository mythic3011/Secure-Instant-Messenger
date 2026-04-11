from __future__ import annotations

import base64
import inspect
from types import SimpleNamespace
from typing import Any, cast

import pytest

from client.api.client import IMClientError
from client.application.chat import (
    OutgoingMessageProjection,
    build_conversation_summaries,
    build_send_message_context,
    load_chat_history_state,
    map_send_message_result,
    process_fetched_history_envelope,
    process_outgoing_message,
    send_message_state,
    sync_chat_history_from_server,
    trust_state_to_view_model,
    trust_view_model_with_fingerprint,
)
from client.application.runtime import ClientRuntime
from client.crypto.session import (
    DHKeypair,
    IdentityKeypair,
    LocalStorageSecurityError,
    make_key_signature,
)
from client.ui.contracts import ChatHistoryResult, SendResult, UIBanner, UIScreenState
from client.use_cases.results import LocalSecurityFailure, NetworkFailure
from client.use_cases.send_message import SendMessageBlocked, SendMessageSucceeded
from shared.protocol import FetchMessagesResponse, MessageEnvelope


def test_chat_feature_module_owns_core_public_symbols() -> None:
    projection_module = inspect.getmodule(OutgoingMessageProjection)
    send_state_module = inspect.getmodule(send_message_state)
    outgoing_module = inspect.getmodule(process_outgoing_message)

    assert projection_module is not None
    assert send_state_module is not None
    assert outgoing_module is not None
    assert projection_module.__name__ == "client.application.chat"
    assert send_state_module.__name__ == "client.application.chat"
    assert outgoing_module.__name__ == "client.application.chat"


def _build_screen_state(
    kind: str,
    *banners: UIBanner,
    disabled_actions: tuple[str, ...] = (),
) -> UIScreenState:
    return UIScreenState(
        kind=cast(Any, kind),
        banners=banners,
        primary_banner=banners[0] if banners else None,
        disabled_actions=disabled_actions,
    )


def _local_security_banner(message: str) -> UIBanner:
    return UIBanner(
        code="message_send_blocked",
        severity="error",
        title="blocked",
        message=message,
        persistent=True,
        dismissible=False,
    )


def _server_error_banner(message: str) -> UIBanner:
    return UIBanner(
        code="server_error",
        severity="error",
        title="server",
        message=message,
    )


def _local_history_banner() -> UIBanner:
    return UIBanner(
        code="local_history_unavailable",
        severity="warning",
        title="history",
        message="history unavailable",
    )


def test_build_send_message_context_uses_runtime_state() -> None:
    runtime = ClientRuntime(
        username="alice",
        client=cast(Any, object()),
        local_keys=cast(Any, object()),
        sessions={"conv-1": cast(Any, object())},
        counters={"conv-1": 3},
    )
    ttl_settings: dict[str, int | None] = {"conv-1": 60}
    peer_usernames = {"bob-id": "bob"}
    persisted: list[str] = []

    context = build_send_message_context(
        runtime=runtime,
        user_id="alice-id",
        peer_usernames=peer_usernames,
        ttl_settings=ttl_settings,
        persist_sessions=lambda: persisted.append("persist"),
    )

    assert context.client is runtime.client
    assert context.local_keys is runtime.local_keys
    assert context.username == "alice"
    assert context.user_id == "alice-id"
    assert context.sessions is runtime.sessions
    assert context.counters is runtime.counters
    assert context.peer_usernames is peer_usernames
    assert context.ttl_settings is ttl_settings


def test_map_send_message_result_returns_blocked_state() -> None:
    result = map_send_message_result(
        SendMessageBlocked(
            reason=LocalSecurityFailure(message="blocked"),
            sent_at=123,
            disable_send=True,
        ),
        build_screen_state=_build_screen_state,
        local_security_banner=_local_security_banner,
        server_error_banner=_server_error_banner,
        network_unavailable_banner=UIBanner(
            code="network_unavailable",
            severity="warning",
            title="offline",
            message="offline",
        ),
    )

    assert result.ok is False
    assert result.sent_at == 123
    assert result.state.kind == "blocked"
    assert result.state.primary_banner is not None
    assert result.state.primary_banner.code == "message_send_blocked"
    assert result.state.disabled_actions == ("send",)


@pytest.mark.asyncio
async def test_send_message_state_maps_success_and_logs_blocked_only() -> None:
    warnings: list[dict[str, object]] = []
    runtime = ClientRuntime(
        username="alice",
        client=cast(Any, object()),
        local_keys=cast(Any, object()),
    )

    async def _execute_send_message(*_args: Any, **_kwargs: Any) -> SendMessageSucceeded:
        return SendMessageSucceeded(sent_at=456)

    result = await send_message_state(
        runtime=runtime,
        user_id="alice-id",
        peer_usernames={"bob-id": "bob"},
        ttl_settings={},
        persist_sessions=lambda: None,
        conversation_id="conv-1",
        peer_id="bob-id",
        plaintext="hello",
        ensure_session_fn=lambda *_args, **_kwargs: cast(Any, None),
        build_screen_state=_build_screen_state,
        local_security_banner=_local_security_banner,
        server_error_banner=_server_error_banner,
        network_unavailable_banner=UIBanner(
            code="network_unavailable",
            severity="warning",
            title="offline",
            message="offline",
        ),
        log_warning=lambda **kwargs: warnings.append(kwargs),
        execute_send_message_fn=_execute_send_message,
    )

    assert result.ok is True
    assert result.sent_at == 456
    assert result.state.kind == "ok"
    assert warnings == []


@pytest.mark.asyncio
async def test_process_outgoing_message_returns_append_projection_on_success() -> None:
    async def _send_message_state(**_kwargs: Any) -> SendResult:
        return SendResult(ok=True, sent_at=789, state=_build_screen_state("ok"))

    projection = await process_outgoing_message(
        conversation_id="conv-1",
        peer_id="bob-id",
        plaintext="hello",
        current_user_id="alice-id",
        ttl_seconds=30,
        send_message_state_fn=_send_message_state,
        build_screen_state=_build_screen_state,
        map_exception_to_banner_fn=lambda _exc: _server_error_banner("unused"),
    )

    assert projection.append_to_chat is True
    assert projection.author_id == "alice-id"
    assert projection.plaintext == "hello"
    assert projection.sent_at == 789
    assert projection.ttl_seconds == 30
    assert projection.result.ok is True


@pytest.mark.asyncio
async def test_process_outgoing_message_maps_imclient_error_to_send_result() -> None:
    async def _raise_imclient_error(**_kwargs: Any) -> SendResult:
        raise IMClientError(409, '{"detail":"Peer key unavailable"}')

    projection = await process_outgoing_message(
        conversation_id="conv-1",
        peer_id="bob-id",
        plaintext="hello",
        current_user_id="alice-id",
        ttl_seconds=None,
        send_message_state_fn=_raise_imclient_error,
        build_screen_state=_build_screen_state,
        map_exception_to_banner_fn=lambda exc: UIBanner(
            code="server_error",
            severity="error",
            title="server",
            message=str(exc),
        ),
    )

    assert projection.append_to_chat is False
    assert projection.result.ok is False
    assert projection.result.state.kind == "error"
    assert projection.result.state.primary_banner is not None
    assert projection.result.state.primary_banner.code == "server_error"


def test_map_send_message_result_returns_network_banner() -> None:
    result = map_send_message_result(
        NetworkFailure(),
        build_screen_state=_build_screen_state,
        local_security_banner=_local_security_banner,
        server_error_banner=_server_error_banner,
        network_unavailable_banner=UIBanner(
            code="network_unavailable",
            severity="warning",
            title="offline",
            message="offline",
        ),
    )

    assert result.ok is False
    assert result.state.primary_banner is not None
    assert result.state.primary_banner.code == "network_unavailable"


@pytest.mark.asyncio
async def test_load_chat_history_state_returns_degraded_result_on_local_security_failure() -> None:
    warnings: list[dict[str, object]] = []

    async def _raise_get_messages(*_args: Any, **_kwargs: Any) -> tuple[dict[str, Any], ...]:
        raise LocalStorageSecurityError("broken history")

    result = await load_chat_history_state(
        conversation_id="conv-1",
        build_screen_state=_build_screen_state,
        local_history_unavailable_banner=_local_history_banner(),
        log_warning=lambda **kwargs: warnings.append(kwargs),
        get_messages_fn=_raise_get_messages,
    )

    assert result == ChatHistoryResult(
        state=_build_screen_state("degraded", _local_history_banner()),
        messages=(),
    )
    assert warnings
    assert warnings[0]["event"] == "chat_history_unavailable"


def test_trust_state_to_view_model_returns_banner_for_unverified_peer() -> None:
    runtime = ClientRuntime(
        sessions={
            "conv-1": cast(
                Any,
                SimpleNamespace(
                    session_key=SimpleNamespace(peer_id="bob-id"),
                    identity_key_cache=SimpleNamespace(
                        get_trust_state=lambda _peer_id: SimpleNamespace(
                            verified=False,
                            key_changed=False,
                        )
                    ),
                ),
            )
        }
    )

    result = trust_state_to_view_model(
        runtime=runtime,
        conversation_id="conv-1",
        key_changed_banner=UIBanner(
            code="key_changed",
            severity="error",
            title="changed",
            message="changed",
        ),
        trust_unverified_banner=UIBanner(
            code="trust_unverified",
            severity="warning",
            title="verify",
            message="verify",
        ),
    )

    assert result is not None
    assert result.requires_action is True
    assert result.banner is not None
    assert result.banner.code == "trust_unverified"


def test_trust_view_model_with_fingerprint_uses_compute_function() -> None:
    peer_pub = b"peer-pub"
    runtime = ClientRuntime(
        local_keys=cast(
            Any,
            SimpleNamespace(identity_kp=SimpleNamespace(public_bytes=lambda: b"self-pub")),
        ),
        sessions={
            "conv-1": cast(
                Any,
                SimpleNamespace(
                    session_key=SimpleNamespace(peer_id="bob-id"),
                    identity_key_cache=SimpleNamespace(
                        get_trust_state=lambda _peer_id: SimpleNamespace(
                            verified=True,
                            key_changed=False,
                        ),
                        get=lambda _peer_id: peer_pub,
                    ),
                ),
            )
        },
    )

    result = trust_view_model_with_fingerprint(
        runtime=runtime,
        conversation_id="conv-1",
        key_changed_banner=UIBanner(
            code="key_changed",
            severity="error",
            title="changed",
            message="changed",
        ),
        trust_unverified_banner=UIBanner(
            code="trust_unverified",
            severity="warning",
            title="verify",
            message="verify",
        ),
        compute_fingerprint_fn=lambda mine, peer: f"{mine.decode()}->{peer.decode()}",
    )

    assert result is not None
    assert result.fingerprint == "self-pub->peer-pub"


def test_build_conversation_summaries_projects_requires_action_from_trust() -> None:
    runtime = ClientRuntime(
        sessions={
            "conv-1": cast(
                Any,
                SimpleNamespace(
                    session_key=SimpleNamespace(peer_id="bob-id"),
                    identity_key_cache=SimpleNamespace(
                        get_trust_state=lambda _peer_id: SimpleNamespace(
                            verified=False,
                            key_changed=False,
                        )
                    ),
                ),
            )
        }
    )

    summaries = build_conversation_summaries(
        runtime=runtime,
        conversations=[
            {
                "id": "conv-1",
                "peer_id": "bob-id",
                "peer_username": "bob",
                "unread_count": 2,
            },
            {
                "id": "conv-2",
                "peer_id": "carol-id",
                "peer_username": "carol",
                "unread_count": 0,
            },
        ],
        key_changed_banner=UIBanner(
            code="key_changed",
            severity="error",
            title="changed",
            message="changed",
        ),
        trust_unverified_banner=UIBanner(
            code="trust_unverified",
            severity="warning",
            title="verify",
            message="verify",
        ),
    )

    assert summaries[0].requires_action is True
    assert summaries[0].primary_banner is not None
    assert summaries[0].primary_banner.code == "trust_unverified"
    assert summaries[1].requires_action is False
    assert summaries[1].primary_banner is None


def _history_envelope(
    *,
    message_id: str,
    sender_id: str,
    conversation_id: str = "conv-1",
    counter: int = 0,
    sent_at: int = 100,
    eph_pub_b64: str | None = None,
    conv_dh_pub_b64: str | None = None,
) -> MessageEnvelope:
    return MessageEnvelope(
        id=message_id,
        sender_id=sender_id,
        recipient_id="alice-id",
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
async def test_sync_chat_history_from_server_processes_oldest_peer_messages_only() -> None:
    runtime = ClientRuntime(
        client=cast(Any, SimpleNamespace(fetch_messages=None)),
        username="alice",
    )
    processed: list[str] = []
    newest_own = _history_envelope(message_id="msg-3", sender_id="alice-id", sent_at=300)
    middle_peer = _history_envelope(message_id="msg-2", sender_id="bob-id", sent_at=200)
    oldest_peer = _history_envelope(message_id="msg-1", sender_id="bob-id", sent_at=100)

    async def _fetch_messages(
        conversation_id: str,
        before_id: str | None = None,
        limit: int = 50,
    ) -> FetchMessagesResponse:
        assert conversation_id == "conv-1"
        assert before_id is None
        assert limit == 50
        return FetchMessagesResponse(
            messages=[newest_own, middle_peer, oldest_peer],
            has_more=False,
            next_cursor=None,
        )

    async def _process(envelope: MessageEnvelope) -> None:
        processed.append(envelope.id)

    client = cast(Any, runtime.client)
    client.fetch_messages = _fetch_messages

    await sync_chat_history_from_server(
        runtime=runtime,
        user_id="alice-id",
        conversation_id="conv-1",
        log_warning=lambda **_kwargs: None,
        process_fetched_history_envelope_fn=_process,
    )

    assert processed == ["msg-1", "msg-2"]


@pytest.mark.asyncio
async def test_process_fetched_history_envelope_bootstraps_session_and_persists() -> None:
    runtime = ClientRuntime(
        client=cast(Any, SimpleNamespace(get_keys=None)),
        username="alice",
        local_keys=cast(Any, SimpleNamespace(identity_kp=object(), dh_kp=object())),
    )
    persisted: list[str] = []
    saved_messages: list[dict[str, object]] = []
    upserted: list[dict[str, object]] = []
    acked: list[tuple[str, str]] = []
    peer_usernames = {"bob-id": "bob"}

    envelope = _history_envelope(
        message_id="msg-1",
        sender_id="bob-id",
        eph_pub_b64=base64.b64encode(b"peer-eph").decode(),
        conv_dh_pub_b64=base64.b64encode(b"peer-conv").decode(),
    )
    peer_identity = IdentityKeypair.generate()
    peer_dh = DHKeypair.generate()

    async def _get_keys(username: str) -> Any:
        assert username == "bob"
        return SimpleNamespace(
            identity_pub_b64=base64.b64encode(peer_identity.public_bytes()).decode(),
            dh_pub_b64=base64.b64encode(peer_dh.public_bytes()).decode(),
            key_sig_b64=base64.b64encode(make_key_signature(peer_identity, peer_dh)).decode(),
            user_id="bob-id",
            username="bob",
            uploaded_at=123,
        )

    async def _save_message(**kwargs: object) -> None:
        saved_messages.append(cast(dict[str, object], kwargs))

    async def _upsert_conversation(**kwargs: object) -> None:
        upserted.append(cast(dict[str, object], kwargs))

    async def _send_ack(message_id: str, conversation_id: str) -> None:
        acked.append((message_id, conversation_id))

    client = cast(Any, runtime.client)
    client.get_keys = _get_keys

    await process_fetched_history_envelope(
        runtime=runtime,
        user_id="alice-id",
        envelope=envelope,
        peer_usernames=peer_usernames,
        persist_sessions=lambda: persisted.append("persist"),
        send_delivery_ack_fn=_send_ack,
        save_message_fn=_save_message,
        upsert_conversation_fn=_upsert_conversation,
        derive_session_key_as_responder_fn=lambda **_kwargs: SimpleNamespace(
            raw=b"k" * 32,
            conversation_id="conv-1",
            peer_id="bob-id",
        ),
        derive_ratchet_chains_fn=lambda *_args, **_kwargs: (SimpleNamespace(), SimpleNamespace()),
        decrypt_envelope_fn=lambda **_kwargs: "hello from history",
        log_warning=lambda **_kwargs: None,
        log_invalid_peer_bundle_fn=lambda **_kwargs: None,
    )

    assert "conv-1" in runtime.sessions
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
