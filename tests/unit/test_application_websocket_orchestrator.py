from __future__ import annotations

import base64
import inspect
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from client.api.client import IMClientError
from client.application.runtime import ClientRuntime
from client.application.websocket import (
    ConversationRefreshProjection,
    IncomingMessageApplied,
    IncomingMessagePipelineResult,
    IncomingMessageRejected,
    IncomingMessageStoreFailure,
    IncomingSessionPrepared,
    apply_delivery_ack,
    decrypt_incoming_message,
    prepare_incoming_payload,
    prepare_incoming_session,
    process_incoming_message,
    project_incoming_plaintext,
    send_delivery_ack,
)
from client.crypto.session import (
    InvalidPeerBundleError,
    KeyChangeWarning,
    LocalStorageSecurityError,
)
from client.ui.contracts import UIBanner
from shared.protocol import MessageEnvelope


def test_websocket_feature_module_owns_core_public_symbols() -> None:
    pipeline_module = inspect.getmodule(IncomingMessagePipelineResult)
    payload_module = inspect.getmodule(prepare_incoming_payload)
    session_module = inspect.getmodule(prepare_incoming_session)
    decrypt_module = inspect.getmodule(decrypt_incoming_message)
    process_module = inspect.getmodule(process_incoming_message)

    assert pipeline_module is not None
    assert payload_module is not None
    assert session_module is not None
    assert decrypt_module is not None
    assert process_module is not None
    assert pipeline_module.__name__ == "client.application.websocket"
    assert payload_module.__name__ == "client.application.websocket"
    assert session_module.__name__ == "client.application.websocket"
    assert decrypt_module.__name__ == "client.application.websocket"
    assert process_module.__name__ == "client.application.websocket"


@pytest.mark.asyncio
async def test_apply_delivery_ack_ignores_missing_message_id() -> None:
    updates: list[tuple[str, str]] = []

    async def _update_delivery_status(message_id: str, status: str) -> None:
        updates.append((message_id, status))

    await apply_delivery_ack(
        payload={},
        update_delivery_status_fn=_update_delivery_status,
    )

    assert updates == []


@pytest.mark.asyncio
async def test_apply_delivery_ack_marks_message_delivered() -> None:
    updates: list[tuple[str, str]] = []

    async def _update_delivery_status(message_id: str, status: str) -> None:
        updates.append((message_id, status))

    await apply_delivery_ack(
        payload={"message_id": "msg-1"},
        update_delivery_status_fn=_update_delivery_status,
    )

    assert updates == [("msg-1", "delivered")]


@pytest.mark.asyncio
async def test_send_delivery_ack_logs_expected_server_failure() -> None:
    warnings: list[dict[str, object]] = []

    class _Client:
        async def send_ack(self, _ack: object) -> None:
            raise IMClientError(409, '{"detail":"already acked"}')

    await send_delivery_ack(
        runtime=ClientRuntime(client=cast(Any, _Client())),
        message_id="msg-1",
        conversation_id="conv-1",
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert warnings == [
        {"event": "delivery_ack_failed", "message_id": "msg-1", "err": "HTTP 409: already acked"}
    ]


@pytest.mark.asyncio
async def test_send_delivery_ack_logs_network_failure() -> None:
    warnings: list[dict[str, object]] = []

    class _Client:
        async def send_ack(self, _ack: object) -> None:
            raise httpx.ConnectError("offline")

    await send_delivery_ack(
        runtime=ClientRuntime(client=cast(Any, _Client())),
        message_id="msg-1",
        conversation_id="conv-1",
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert warnings
    assert warnings[0]["event"] == "delivery_ack_network_error"


def _envelope() -> MessageEnvelope:
    return MessageEnvelope(
        id="msg-1",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64="MDAwMDAwMDAwMDAwMDAwMA==",
        ciphertext_b64="Y2lwaGVydGV4dA==",
        sent_at=100,
    )


@pytest.mark.asyncio
async def test_project_incoming_plaintext_for_active_chat_returns_delivery_projection() -> None:
    saved: list[dict[str, object]] = []
    upserts: list[dict[str, object]] = []
    persisted: list[str] = []

    async def _save_message(**kwargs: object) -> None:
        saved.append(cast(dict[str, object], kwargs))

    async def _upsert_conversation(**kwargs: object) -> None:
        upserts.append(cast(dict[str, object], kwargs))

    projection = await project_incoming_plaintext(
        runtime=ClientRuntime(username="alice"),
        user_id="alice-id",
        envelope=_envelope(),
        plaintext="hello",
        peer_usernames={"bob-id": "bob"},
        active_conversation_id="conv-1",
        should_refresh_inactive_conversation=False,
        key_changed=True,
        trust_state_to_view_model_fn=lambda _conv_id: None,
        persist_sessions=lambda: persisted.append("persist"),
        save_message_fn=_save_message,
        upsert_conversation_fn=_upsert_conversation,
        increment_unread_fn=_unexpected_increment,
        get_conversations_fn=_unexpected_get_conversations,
        log_warning=lambda **_kwargs: None,
    )

    assert projection == IncomingMessageApplied(delivered_to_active_chat=True, key_changed=True)
    assert saved[0]["delivery_status"] == "delivered"
    assert upserts[0]["peer_username"] == "bob"
    assert persisted == ["persist"]


@pytest.mark.asyncio
async def test_project_incoming_plaintext_for_inactive_chat_builds_refresh_projection() -> None:
    unread_updates: list[str] = []

    async def _increment_unread(conversation_id: str) -> None:
        unread_updates.append(conversation_id)

    projection = await project_incoming_plaintext(
        runtime=ClientRuntime(username="alice"),
        user_id="alice-id",
        envelope=_envelope(),
        plaintext="hello",
        peer_usernames={"bob-id": "bob"},
        active_conversation_id=None,
        should_refresh_inactive_conversation=True,
        key_changed=False,
        trust_state_to_view_model_fn=lambda _conv_id: type(
            "_Trust",
            (),
            {
                "requires_action": True,
                "banner": UIBanner(
                    code="key_changed",
                    severity="error",
                    title="changed",
                    message="changed",
                ),
            },
        )(),
        persist_sessions=lambda: None,
        save_message_fn=_noop_save_message,
        upsert_conversation_fn=_noop_upsert_conversation,
        increment_unread_fn=_increment_unread,
        get_conversations_fn=lambda: _conversation_rows(),
        log_warning=lambda **_kwargs: None,
    )

    assert projection == IncomingMessageApplied(
        delivered_to_active_chat=False,
        key_changed=False,
        refresh=ConversationRefreshProjection(
            conversation_id="conv-1",
            unread_count=3,
            requires_action=True,
            primary_banner=UIBanner(
                code="key_changed",
                severity="error",
                title="changed",
                message="changed",
            ),
        ),
    )
    assert unread_updates == ["conv-1"]


@pytest.mark.asyncio
async def test_project_incoming_plaintext_returns_store_failure_for_active_chat() -> None:
    warnings: list[dict[str, object]] = []

    async def _save_message(**_kwargs: object) -> None:
        raise LocalStorageSecurityError("no storage key")

    projection = await project_incoming_plaintext(
        runtime=ClientRuntime(username="alice"),
        user_id="alice-id",
        envelope=_envelope(),
        plaintext="hello",
        peer_usernames={"bob-id": "bob"},
        active_conversation_id="conv-1",
        should_refresh_inactive_conversation=False,
        key_changed=False,
        trust_state_to_view_model_fn=lambda _conv_id: None,
        persist_sessions=lambda: None,
        save_message_fn=_save_message,
        upsert_conversation_fn=_unexpected_upsert_object,
        increment_unread_fn=_unexpected_increment,
        get_conversations_fn=_unexpected_get_conversations,
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert projection == IncomingMessageStoreFailure(show_local_history_unavailable=True)
    assert warnings
    assert warnings[0]["event"] == "incoming_message_store_failed"


@pytest.mark.asyncio
async def test_prepare_incoming_session_bootstraps_missing_session() -> None:
    persisted: list[str] = []
    invalid_logs: list[dict[str, object]] = []
    runtime = ClientRuntime(
        username="alice",
        client=cast(Any, SimpleNamespace(get_keys=None)),
        local_keys=cast(Any, SimpleNamespace(identity_kp=object(), dh_kp=object())),
    )
    envelope = MessageEnvelope(
        id="msg-bootstrap",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        eph_pub_b64=base64.b64encode(b"peer-eph").decode(),
        conv_dh_pub_b64=base64.b64encode(b"peer-conv").decode(),
        sent_at=100,
    )

    async def _get_keys(_peer_username: str) -> object:
        return SimpleNamespace(identity_pub=b"identity", dh_pub=b"dh")

    monkey_client = cast(Any, runtime.client)
    monkey_client.get_keys = _get_keys

    projection = await prepare_incoming_session(
        runtime=runtime,
        user_id="alice-id",
        envelope=envelope,
        peer_usernames={"bob-id": "bob"},
        persist_sessions=lambda: persisted.append("persist"),
        log_warning=lambda **_kwargs: None,
        log_invalid_peer_bundle_fn=lambda **kwargs: invalid_logs.append(kwargs),
        validate_decode_and_bind_peer_bundle_fn=lambda *_args, **_kwargs: SimpleNamespace(
            identity_pub=b"identity",
            dh_pub=b"dh",
        ),
        derive_session_key_as_responder_fn=lambda **_kwargs: SimpleNamespace(
            raw=b"session-key",
            peer_id="bob-id",
        ),
        derive_ratchet_chains_fn=lambda *_args, **_kwargs: ("send-chain", "recv-chain"),
        check_and_update_verified_peer_bundle_fn=lambda *_args, **_kwargs: False,
    )

    assert projection is not None
    assert isinstance(projection, IncomingSessionPrepared)
    assert projection.key_changed is False
    assert projection.state.recv_chain == "recv-chain"
    assert runtime.sessions["conv-1"] is projection.state
    assert persisted == ["persist", "persist"]
    assert invalid_logs == []


@pytest.mark.asyncio
async def test_prepare_incoming_session_marks_key_changed_on_warning() -> None:
    persisted: list[str] = []
    cache = cast(Any, SimpleNamespace())
    state = SimpleNamespace(
        recv_chain="recv-chain",
        replay_protector=object(),
        identity_key_cache=cache,
    )
    runtime = ClientRuntime(
        username="alice",
        client=cast(Any, SimpleNamespace(get_keys=None)),
        sessions={"conv-1": cast(Any, state)},
    )
    envelope = MessageEnvelope(
        id="msg-rekey",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        eph_pub_b64=base64.b64encode(b"rekey").decode(),
        sent_at=100,
    )

    async def _get_keys(_peer_username: str) -> object:
        return object()

    monkey_client = cast(Any, runtime.client)
    monkey_client.get_keys = _get_keys

    def _raise_key_change(*_args: object, **_kwargs: object) -> bool:
        raise KeyChangeWarning("bob-id", b"old", b"new")

    projection = await prepare_incoming_session(
        runtime=runtime,
        user_id="alice-id",
        envelope=envelope,
        peer_usernames={"bob-id": "bob"},
        persist_sessions=lambda: persisted.append("persist"),
        log_warning=lambda **_kwargs: None,
        log_invalid_peer_bundle_fn=lambda **_kwargs: None,
        validate_decode_and_bind_peer_bundle_fn=lambda *_args, **_kwargs: object(),
        check_and_update_verified_peer_bundle_fn=_raise_key_change,
    )

    assert projection == IncomingSessionPrepared(state=cast(Any, state), key_changed=True)
    assert persisted == ["persist"]


@pytest.mark.asyncio
async def test_prepare_incoming_session_logs_invalid_bundle_rejection() -> None:
    invalid_logs: list[dict[str, object]] = []
    runtime = ClientRuntime(
        username="alice",
        client=cast(Any, SimpleNamespace(get_keys=None)),
        local_keys=cast(Any, SimpleNamespace(identity_kp=object(), dh_kp=object())),
    )
    envelope = MessageEnvelope(
        id="msg-invalid-bundle",
        sender_id="bob-id",
        recipient_id="alice-id",
        conversation_id="conv-1",
        counter=0,
        nonce_b64=base64.b64encode(b"0" * 12).decode(),
        ciphertext_b64=base64.b64encode(b"cipher").decode(),
        eph_pub_b64=base64.b64encode(b"peer-eph").decode(),
        conv_dh_pub_b64=base64.b64encode(b"peer-conv").decode(),
        sent_at=100,
    )

    async def _get_keys(_peer_username: str) -> object:
        return object()

    monkey_client = cast(Any, runtime.client)
    monkey_client.get_keys = _get_keys

    def _raise_invalid(*_args: object, **_kwargs: object) -> object:
        raise InvalidPeerBundleError("bad bundle")

    projection = await prepare_incoming_session(
        runtime=runtime,
        user_id="alice-id",
        envelope=envelope,
        peer_usernames={"bob-id": "bob"},
        persist_sessions=lambda: None,
        log_warning=lambda **_kwargs: None,
        log_invalid_peer_bundle_fn=lambda **kwargs: invalid_logs.append(kwargs),
        validate_decode_and_bind_peer_bundle_fn=_raise_invalid,
    )

    assert projection is None
    assert invalid_logs
    assert invalid_logs[0]["event"] == "incoming_peer_bundle_rejected"


@pytest.mark.asyncio
async def test_project_incoming_plaintext_skips_refresh_lookup_when_not_needed() -> None:
    unread_updates: list[str] = []

    async def _increment_unread(conversation_id: str) -> None:
        unread_updates.append(conversation_id)

    projection = await project_incoming_plaintext(
        runtime=ClientRuntime(username="alice"),
        user_id="alice-id",
        envelope=_envelope(),
        plaintext="hello",
        peer_usernames={"bob-id": "bob"},
        active_conversation_id=None,
        should_refresh_inactive_conversation=False,
        key_changed=False,
        trust_state_to_view_model_fn=lambda _conv_id: None,
        persist_sessions=lambda: None,
        save_message_fn=_noop_save_message,
        upsert_conversation_fn=_noop_upsert_conversation,
        increment_unread_fn=_increment_unread,
        get_conversations_fn=_unexpected_get_conversations,
        log_warning=lambda **_kwargs: None,
    )

    assert projection == IncomingMessageApplied(
        delivered_to_active_chat=False,
        key_changed=False,
    )
    assert unread_updates == ["conv-1"]


def test_decrypt_incoming_message_returns_plaintext() -> None:
    warnings: list[dict[str, object]] = []

    result = decrypt_incoming_message(
        envelope=_envelope(),
        recv_chain=object(),
        replay_protector=object(),
        decrypt_envelope_fn=lambda **_kwargs: "hello",
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert result == "hello"
    assert warnings == []


def test_decrypt_incoming_message_returns_rejected_marker_for_security_error() -> None:
    warnings: list[dict[str, object]] = []

    def _raise_security(**_kwargs: object) -> str:
        raise LocalStorageSecurityError("tampered")

    result = decrypt_incoming_message(
        envelope=_envelope(),
        recv_chain=object(),
        replay_protector=object(),
        decrypt_envelope_fn=_raise_security,
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert result == IncomingMessageRejected(kind="security")
    assert warnings
    assert warnings[0]["event"] == "incoming_message_rejected"


def test_decrypt_incoming_message_returns_rejected_marker_for_malformed_message() -> None:
    warnings: list[dict[str, object]] = []

    def _raise_malformed(**_kwargs: object) -> str:
        raise ValueError("bad ciphertext")

    result = decrypt_incoming_message(
        envelope=_envelope(),
        recv_chain=object(),
        replay_protector=object(),
        decrypt_envelope_fn=_raise_malformed,
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert result == IncomingMessageRejected(kind="malformed")
    assert warnings
    assert warnings[0]["event"] == "incoming_message_malformed"


def test_prepare_incoming_payload_returns_validated_envelope() -> None:
    runtime = ClientRuntime(client=cast(Any, object()))
    envelope = _envelope()
    warnings: list[dict[str, object]] = []

    result = prepare_incoming_payload(
        payload={"id": "msg-1"},
        runtime=runtime,
        model_validate_fn=lambda _payload: envelope,
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert result is envelope
    assert warnings == []


def test_prepare_incoming_payload_logs_invalid_payload() -> None:
    runtime = ClientRuntime(client=cast(Any, object()))
    warnings: list[dict[str, object]] = []

    result = prepare_incoming_payload(
        payload={"id": "msg-1"},
        runtime=runtime,
        model_validate_fn=lambda _payload: MessageEnvelope.model_validate({}),
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert result is None
    assert warnings
    assert warnings[0]["event"] == "incoming_message_invalid"


def test_prepare_incoming_payload_returns_none_when_runtime_client_missing() -> None:
    envelope = _envelope()
    warnings: list[dict[str, object]] = []

    result = prepare_incoming_payload(
        payload={"id": "msg-1"},
        runtime=ClientRuntime(client=None),
        model_validate_fn=lambda _payload: envelope,
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert result is None
    assert warnings == []


@pytest.mark.asyncio
async def test_process_incoming_message_returns_pipeline_result() -> None:
    session = SimpleNamespace(
        recv_chain="recv-chain",
        replay_protector=object(),
        identity_key_cache=cast(Any, SimpleNamespace()),
    )
    runtime = ClientRuntime(
        client=cast(Any, object()),
        sessions={"conv-1": cast(Any, session)},
    )
    envelope = _envelope()

    async def _save_message(**_kwargs: object) -> None:
        return None

    async def _upsert_conversation(**_kwargs: object) -> None:
        return None

    async def _increment_unread(_conversation_id: str) -> None:
        return None

    async def _get_conversations() -> list[dict[str, Any]]:
        return []

    result = await process_incoming_message(
        payload={"id": "msg-1"},
        runtime=runtime,
        user_id="alice-id",
        peer_usernames={"bob-id": "bob"},
        active_conversation_id="conv-1",
        should_refresh_inactive_conversation=False,
        trust_state_to_view_model_fn=lambda _conv_id: None,
        persist_sessions=lambda: None,
        save_message_fn=_save_message,
        upsert_conversation_fn=_upsert_conversation,
        increment_unread_fn=_increment_unread,
        get_conversations_fn=_get_conversations,
        log_warning=lambda **_kwargs: None,
        log_invalid_peer_bundle_fn=lambda **_kwargs: None,
        model_validate_fn=lambda _payload: envelope,
        decrypt_envelope_fn=lambda **_kwargs: "hello",
    )

    assert result == IncomingMessagePipelineResult(
        envelope=envelope,
        plaintext="hello",
        projection=IncomingMessageApplied(
            delivered_to_active_chat=True,
            key_changed=False,
        ),
    )


async def _noop_save_message(**_kwargs: object) -> None:
    return None


async def _noop_upsert_conversation(**_kwargs: object) -> None:
    return None


async def _unexpected_increment(_conversation_id: str) -> None:
    msg = "increment_unread should not be called"
    raise AssertionError(msg)


async def _unexpected_get_conversations() -> list[dict[str, Any]]:
    msg = "get_conversations should not be called"
    raise AssertionError(msg)


async def _unexpected_upsert_object(**_kwargs: object) -> None:
    msg = "upsert_conversation should not be called"
    raise AssertionError(msg)


async def _conversation_rows() -> list[dict[str, Any]]:
    return [
        {
            "id": "conv-1",
            "peer_id": "bob-id",
            "peer_username": "bob",
            "last_message_at": 100,
            "unread_count": 3,
        }
    ]
