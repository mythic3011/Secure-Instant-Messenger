from __future__ import annotations

from typing import Any, cast

import httpx
import pytest

from client.api.client import IMClientError
from client.application.runtime import ClientRuntime
from client.application.websocket_orchestrator import (
    ConversationRefreshProjection,
    IncomingMessageApplied,
    IncomingMessageStoreFailure,
    apply_delivery_ack,
    project_incoming_plaintext,
    send_delivery_ack,
)
from client.crypto.session import LocalStorageSecurityError
from client.ui.contracts import UIBanner
from shared.protocol import MessageEnvelope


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
