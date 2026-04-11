from __future__ import annotations

import base64
import binascii
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
from pydantic import ValidationError

from client.api.client import IMClientError
from client.application.runtime import ClientRuntime
from client.crypto.session import (
    IdentityKeyCache,
    InvalidPeerBundleError,
    KeyChangeWarning,
    LocalStorageSecurityError,
    ReplayProtector,
    SecurityError,
    check_and_update_verified_peer_bundle,
    derive_ratchet_chains,
    derive_session_key_as_responder,
    validate_decode_and_bind_peer_bundle,
)
from client.crypto.storage import SessionState
from client.ui.contracts import UIBanner
from shared.protocol import DeliveryAck, DeliveryStatus, MessageEnvelope


@dataclass(frozen=True)
class ConversationRefreshProjection:
    conversation_id: str
    unread_count: int
    requires_action: bool
    primary_banner: UIBanner | None


@dataclass(frozen=True)
class IncomingMessageApplied:
    delivered_to_active_chat: bool
    key_changed: bool
    refresh: ConversationRefreshProjection | None = None


@dataclass(frozen=True)
class IncomingMessageStoreFailure:
    show_local_history_unavailable: bool


@dataclass(frozen=True)
class IncomingSessionPrepared:
    state: SessionState
    key_changed: bool


@dataclass(frozen=True)
class IncomingMessageRejected:
    kind: str


@dataclass(frozen=True)
class IncomingMessagePipelineResult:
    envelope: MessageEnvelope
    plaintext: str
    projection: IncomingMessageApplied | IncomingMessageStoreFailure


def prepare_incoming_payload(
    *,
    payload: dict[str, Any],
    runtime: ClientRuntime,
    model_validate_fn: Callable[[dict[str, Any]], MessageEnvelope],
    log_warning: Callable[..., None],
) -> MessageEnvelope | None:
    try:
        envelope = model_validate_fn(payload)
    except ValidationError as exc:
        log_warning(event="incoming_message_invalid", err=str(exc))
        return None

    if runtime.client is None:
        return None

    return envelope


async def apply_delivery_ack(
    *,
    payload: dict[str, Any],
    update_delivery_status_fn: Callable[[str, str], Awaitable[None]],
) -> None:
    message_id = payload.get("message_id")
    if not message_id:
        return
    await update_delivery_status_fn(message_id, "delivered")


async def send_delivery_ack(
    *,
    runtime: ClientRuntime,
    message_id: str,
    conversation_id: str,
    log_warning: Callable[..., None],
) -> None:
    if runtime.client is None:
        return
    try:
        await runtime.client.send_ack(
            DeliveryAck(
                message_id=message_id,
                conversation_id=conversation_id,
            )
        )
    except IMClientError as exc:
        log_warning(event="delivery_ack_failed", message_id=message_id, err=str(exc))
    except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
        log_warning(
            event="delivery_ack_network_error",
            message_id=message_id,
            err=str(exc),
        )


async def project_incoming_plaintext(
    *,
    runtime: ClientRuntime,
    user_id: str | None,
    envelope: MessageEnvelope,
    plaintext: str,
    peer_usernames: dict[str, str],
    active_conversation_id: str | None,
    should_refresh_inactive_conversation: bool,
    key_changed: bool,
    trust_state_to_view_model_fn: Callable[[str], Any | None],
    persist_sessions: Callable[[], None],
    save_message_fn: Callable[..., Awaitable[None]],
    upsert_conversation_fn: Callable[..., Awaitable[None]],
    increment_unread_fn: Callable[[str], Awaitable[None]],
    get_conversations_fn: Callable[[], Awaitable[list[dict[str, Any]]]],
    log_warning: Callable[..., None],
) -> IncomingMessageApplied | IncomingMessageStoreFailure:
    conv_id = envelope.conversation_id
    peer_id = envelope.sender_id
    my_id = user_id or runtime.username
    is_active = active_conversation_id == conv_id

    try:
        await save_message_fn(
            id=envelope.id,
            conversation_id=conv_id,
            sender_id=peer_id,
            recipient_id=my_id,
            counter=envelope.counter,
            plaintext=plaintext,
            sent_at=envelope.sent_at,
            ttl_seconds=envelope.ttl_seconds,
            delivery_status=DeliveryStatus.DELIVERED.value,
        )
    except (LocalStorageSecurityError, SecurityError) as exc:
        log_warning(
            event="incoming_message_store_failed",
            conversation_id=conv_id,
            message_id=envelope.id,
            error=type(exc).__name__,
        )
        return IncomingMessageStoreFailure(show_local_history_unavailable=is_active)

    persist_sessions()
    await upsert_conversation_fn(
        id=conv_id,
        peer_id=peer_id,
        peer_username=peer_usernames.get(peer_id, peer_id),
        last_message_at=envelope.sent_at,
        unread_count=0,
    )

    if is_active:
        return IncomingMessageApplied(
            delivered_to_active_chat=True,
            key_changed=key_changed,
        )

    await increment_unread_fn(conv_id)
    if not should_refresh_inactive_conversation:
        return IncomingMessageApplied(delivered_to_active_chat=False, key_changed=key_changed)

    conversations = await get_conversations_fn()
    conversation = next((c for c in conversations if c["id"] == conv_id), None)
    if conversation is None:
        return IncomingMessageApplied(delivered_to_active_chat=False, key_changed=key_changed)

    trust_view_model = trust_state_to_view_model_fn(conv_id)
    return IncomingMessageApplied(
        delivered_to_active_chat=False,
        key_changed=key_changed,
        refresh=ConversationRefreshProjection(
            conversation_id=conv_id,
            unread_count=conversation["unread_count"],
            requires_action=(trust_view_model.requires_action if trust_view_model else False),
            primary_banner=(trust_view_model.banner if trust_view_model else None),
        ),
    )


async def prepare_incoming_session(
    *,
    runtime: ClientRuntime,
    user_id: str | None,
    envelope: MessageEnvelope,
    peer_usernames: dict[str, str],
    persist_sessions: Callable[[], None],
    log_warning: Callable[..., None],
    log_invalid_peer_bundle_fn: Callable[..., None],
    validate_decode_and_bind_peer_bundle_fn: Callable[..., Any] = (
        validate_decode_and_bind_peer_bundle
    ),
    derive_session_key_as_responder_fn: Callable[..., Any] = derive_session_key_as_responder,
    derive_ratchet_chains_fn: Callable[..., Any] = derive_ratchet_chains,
    check_and_update_verified_peer_bundle_fn: Callable[..., Any] = (
        check_and_update_verified_peer_bundle
    ),
) -> IncomingSessionPrepared | None:
    client = runtime.client
    if client is None:
        return None

    conv_id = envelope.conversation_id
    peer_id = envelope.sender_id
    my_id = user_id or runtime.username

    state = runtime.sessions.get(conv_id)
    if state is None:
        if (
            envelope.eph_pub_b64 is None
            or envelope.conv_dh_pub_b64 is None
            or runtime.local_keys is None
        ):
            return None

        peer_username = peer_usernames.get(peer_id)
        if peer_username is None:
            return None

        try:
            bootstrap_peer_bundle = await client.get_keys(peer_username)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            log_warning(event="get_keys network error", peer=peer_username, err=str(exc))
            return None
        except IMClientError as exc:
            log_warning(event="get_keys failed", peer=peer_username, err=str(exc))
            return None

        try:
            verified_bundle = validate_decode_and_bind_peer_bundle_fn(
                bootstrap_peer_bundle,
                expected_peer_id=peer_id,
                expected_username=peer_username,
            )
            eph_pub = base64.b64decode(envelope.eph_pub_b64, validate=True)
            conv_dh_pub = base64.b64decode(envelope.conv_dh_pub_b64, validate=True)
            session_key = derive_session_key_as_responder_fn(
                my_identity_kp=runtime.local_keys.identity_kp,
                my_dh_kp=runtime.local_keys.dh_kp,
                peer_identity_pub_bytes=verified_bundle.identity_pub,
                peer_dh_pub_bytes=verified_bundle.dh_pub,
                eph_pub_bytes=eph_pub,
                conv_dh_pub_bytes=conv_dh_pub,
                my_user_id=my_id,
                peer_user_id=peer_id,
                conversation_id=conv_id,
            )
            send_chain, recv_chain = derive_ratchet_chains_fn(session_key.raw, initiator=False)
        except InvalidPeerBundleError as exc:
            log_invalid_peer_bundle_fn(
                event="incoming_peer_bundle_rejected",
                peer_id=peer_id,
                bundle=bootstrap_peer_bundle,
                exc=exc,
                conversation_id=conv_id,
                message_id=envelope.id,
                peer_username=peer_username,
            )
            return None
        except (binascii.Error, ValueError) as exc:
            log_warning(
                event="incoming_session_bootstrap_failed",
                conversation_id=conv_id,
                message_id=envelope.id,
                error=type(exc).__name__,
            )
            return None

        cache = IdentityKeyCache()
        check_and_update_verified_peer_bundle_fn(cache, peer_id, verified_bundle)
        state = SessionState(
            session_key=session_key,
            send_chain=send_chain,
            recv_chain=recv_chain,
            replay_protector=ReplayProtector(),
            identity_key_cache=cache,
            next_outbound_counter=0,
        )
        runtime.sessions[conv_id] = state
        persist_sessions()

    key_changed = False
    if envelope.eph_pub_b64:
        peer_username = peer_usernames.get(peer_id)
        if peer_username:
            peer_bundle: object | None = None
            try:
                peer_bundle = await client.get_keys(peer_username)
                verified_bundle = validate_decode_and_bind_peer_bundle_fn(
                    peer_bundle,
                    expected_peer_id=peer_id,
                    expected_username=peer_username,
                )
                key_changed = check_and_update_verified_peer_bundle_fn(
                    state.identity_key_cache,
                    peer_id,
                    verified_bundle,
                )
                persist_sessions()
            except KeyChangeWarning:
                key_changed = True
                persist_sessions()
            except InvalidPeerBundleError as exc:
                log_invalid_peer_bundle_fn(
                    event="key_bundle_refresh_rejected",
                    peer_id=peer_id,
                    bundle=peer_bundle,
                    exc=exc,
                    conversation_id=conv_id,
                    message_id=envelope.id,
                    peer_username=peer_username,
                )
            except IMClientError as exc:
                log_warning(event="key_bundle_refresh_failed", peer=peer_username, err=str(exc))
            except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
                log_warning(
                    event="key_bundle_refresh_network_error",
                    peer=peer_username,
                    err=str(exc),
                )

    return IncomingSessionPrepared(state=state, key_changed=key_changed)


def decrypt_incoming_message(
    *,
    envelope: MessageEnvelope,
    recv_chain: Any,
    replay_protector: Any,
    decrypt_envelope_fn: Callable[..., str],
    log_warning: Callable[..., None],
) -> str | IncomingMessageRejected:
    try:
        return decrypt_envelope_fn(
            recv_chain=recv_chain,
            envelope=envelope,
            replay_protector=replay_protector,
        )
    except SecurityError as exc:
        log_warning(
            event="incoming_message_rejected",
            conversation_id=envelope.conversation_id,
            message_id=envelope.id,
            error=type(exc).__name__,
        )
        return IncomingMessageRejected(kind="security")
    except ValueError as exc:
        log_warning(
            event="incoming_message_malformed",
            conversation_id=envelope.conversation_id,
            message_id=envelope.id,
            err=str(exc),
        )
        return IncomingMessageRejected(kind="malformed")


async def process_incoming_message(
    *,
    payload: dict[str, Any],
    runtime: ClientRuntime,
    user_id: str | None,
    peer_usernames: dict[str, str],
    active_conversation_id: str | None,
    should_refresh_inactive_conversation: bool,
    trust_state_to_view_model_fn: Callable[[str], Any | None],
    persist_sessions: Callable[[], None],
    save_message_fn: Callable[..., Awaitable[None]],
    upsert_conversation_fn: Callable[..., Awaitable[None]],
    increment_unread_fn: Callable[[str], Awaitable[None]],
    get_conversations_fn: Callable[[], Awaitable[list[dict[str, Any]]]],
    log_warning: Callable[..., None],
    log_invalid_peer_bundle_fn: Callable[..., None],
    model_validate_fn: Callable[[dict[str, Any]], MessageEnvelope],
    decrypt_envelope_fn: Callable[..., str],
) -> IncomingMessagePipelineResult | None:
    envelope = prepare_incoming_payload(
        payload=payload,
        runtime=runtime,
        model_validate_fn=model_validate_fn,
        log_warning=log_warning,
    )
    if envelope is None:
        return None

    session_preparation = await prepare_incoming_session(
        runtime=runtime,
        user_id=user_id,
        envelope=envelope,
        peer_usernames=peer_usernames,
        persist_sessions=persist_sessions,
        log_warning=log_warning,
        log_invalid_peer_bundle_fn=log_invalid_peer_bundle_fn,
    )
    if session_preparation is None:
        return None

    plaintext = decrypt_incoming_message(
        envelope=envelope,
        recv_chain=session_preparation.state.recv_chain,
        replay_protector=session_preparation.state.replay_protector,
        decrypt_envelope_fn=decrypt_envelope_fn,
        log_warning=log_warning,
    )
    if isinstance(plaintext, IncomingMessageRejected):
        return None

    projection = await project_incoming_plaintext(
        runtime=runtime,
        user_id=user_id,
        envelope=envelope,
        plaintext=plaintext,
        peer_usernames=peer_usernames,
        active_conversation_id=active_conversation_id,
        should_refresh_inactive_conversation=should_refresh_inactive_conversation,
        key_changed=session_preparation.key_changed,
        trust_state_to_view_model_fn=trust_state_to_view_model_fn,
        persist_sessions=persist_sessions,
        save_message_fn=save_message_fn,
        upsert_conversation_fn=upsert_conversation_fn,
        increment_unread_fn=increment_unread_fn,
        get_conversations_fn=get_conversations_fn,
        log_warning=log_warning,
    )
    return IncomingMessagePipelineResult(
        envelope=envelope,
        plaintext=plaintext,
        projection=projection,
    )
