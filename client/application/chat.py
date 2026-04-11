from __future__ import annotations

import base64
import binascii
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from client.api.client import IMClientError
from client.application.runtime import ClientRuntime
from client.crypto.session import (
    IdentityKeyCache,
    InvalidPeerBundleError,
    LocalStorageSecurityError,
    ReplayProtector,
    SecurityError,
    check_and_update_verified_peer_bundle,
    decrypt_envelope,
    derive_ratchet_chains,
    derive_session_key_as_responder,
    validate_decode_and_bind_peer_bundle,
)
from client.crypto.storage import SessionState
from client.ui.contracts import (
    ChatHistoryResult,
    ConversationSummaryViewModel,
    SendResult,
    TrustViewModel,
    UIBanner,
    UIScreenState,
)
from client.use_cases.results import NetworkFailure, ServerFailure
from client.use_cases.send_message import (
    SendMessageBlocked,
    SendMessageContext,
    SendMessageSucceeded,
    build_and_encrypt,
    execute_send_message,
    save_message,
    upsert_conversation,
)
from shared.protocol import MessageEnvelope


@dataclass(frozen=True)
class OutgoingMessageProjection:
    result: SendResult
    append_to_chat: bool
    author_id: str
    plaintext: str
    sent_at: int | None
    ttl_seconds: int | None


def build_send_message_context(
    *,
    runtime: ClientRuntime,
    user_id: str | None,
    peer_usernames: dict[str, str],
    ttl_settings: dict[str, int | None],
    persist_sessions: Callable[[], None],
) -> SendMessageContext:
    return SendMessageContext(
        client=runtime.client,
        local_keys=runtime.local_keys,
        username=runtime.username,
        user_id=user_id,
        sessions=runtime.sessions,
        peer_usernames=peer_usernames,
        ttl_settings=ttl_settings,
        counters=runtime.counters,
        persist_sessions=persist_sessions,
    )


def trust_state_to_view_model(
    *,
    runtime: ClientRuntime,
    conversation_id: str,
    key_changed_banner: UIBanner,
    trust_unverified_banner: UIBanner,
) -> TrustViewModel | None:
    state = runtime.sessions.get(conversation_id)
    if state is None:
        return None
    trust = state.identity_key_cache.get_trust_state(state.session_key.peer_id)
    if trust is None:
        return None
    banner: UIBanner | None = None
    if trust.key_changed and trust.verified:
        banner = key_changed_banner
    elif not trust.verified:
        banner = trust_unverified_banner
    return TrustViewModel(
        fingerprint="",
        verified=trust.verified,
        key_changed=trust.key_changed,
        requires_action=(trust.key_changed or not trust.verified),
        last_verified_at=None,
        banner=banner,
    )


def trust_view_model_with_fingerprint(
    *,
    runtime: ClientRuntime,
    conversation_id: str,
    key_changed_banner: UIBanner,
    trust_unverified_banner: UIBanner,
    compute_fingerprint_fn: Callable[[bytes, bytes], str],
) -> TrustViewModel | None:
    trust_view_model = trust_state_to_view_model(
        runtime=runtime,
        conversation_id=conversation_id,
        key_changed_banner=key_changed_banner,
        trust_unverified_banner=trust_unverified_banner,
    )
    if trust_view_model is None:
        return None
    state = runtime.sessions.get(conversation_id)
    if state is None or runtime.local_keys is None:
        return trust_view_model
    peer_pub = state.identity_key_cache.get(state.session_key.peer_id)
    if peer_pub is None:
        return trust_view_model
    fingerprint = compute_fingerprint_fn(runtime.local_keys.identity_kp.public_bytes(), peer_pub)
    return TrustViewModel(
        fingerprint=fingerprint,
        verified=trust_view_model.verified,
        key_changed=trust_view_model.key_changed,
        requires_action=trust_view_model.requires_action,
        last_verified_at=trust_view_model.last_verified_at,
        banner=trust_view_model.banner,
    )


def build_conversation_summaries(
    *,
    runtime: ClientRuntime,
    conversations: list[dict[str, Any]],
    key_changed_banner: UIBanner,
    trust_unverified_banner: UIBanner,
) -> list[ConversationSummaryViewModel]:
    summaries: list[ConversationSummaryViewModel] = []
    for conversation in conversations:
        trust_view_model = trust_state_to_view_model(
            runtime=runtime,
            conversation_id=conversation["id"],
            key_changed_banner=key_changed_banner,
            trust_unverified_banner=trust_unverified_banner,
        )
        summaries.append(
            ConversationSummaryViewModel(
                conv_id=conversation["id"],
                peer_id=conversation["peer_id"],
                peer_username=conversation["peer_username"],
                unread_count=conversation.get("unread_count", 0),
                requires_action=(trust_view_model.requires_action if trust_view_model else False),
                primary_banner=(trust_view_model.banner if trust_view_model else None),
            )
        )
    return summaries


async def load_chat_history_state(
    *,
    conversation_id: str,
    build_screen_state: Callable[..., UIScreenState],
    local_history_unavailable_banner: UIBanner,
    log_warning: Callable[..., None],
    get_messages_fn: Callable[..., Awaitable[tuple[dict[str, Any], ...] | list[dict[str, Any]]]],
) -> ChatHistoryResult:
    try:
        messages = tuple(await get_messages_fn(conversation_id, limit=50))
        kind = "empty" if not messages else "ok"
        return ChatHistoryResult(state=build_screen_state(kind), messages=messages)
    except (LocalStorageSecurityError, SecurityError) as exc:
        log_warning(
            event="chat_history_unavailable",
            conversation_id=conversation_id,
            error=type(exc).__name__,
        )
        return ChatHistoryResult(
            state=build_screen_state("degraded", local_history_unavailable_banner),
            messages=(),
        )


async def sync_chat_history_from_server(
    *,
    runtime: ClientRuntime,
    user_id: str | None,
    conversation_id: str,
    log_warning: Callable[..., None],
    process_fetched_history_envelope_fn: Callable[[MessageEnvelope], Awaitable[None]],
) -> None:
    if runtime.client is None:
        return

    pages: list[list[MessageEnvelope]] = []
    before_id: str | None = None
    while True:
        try:
            response = await runtime.client.fetch_messages(conversation_id, before_id=before_id)
        except IMClientError as exc:
            log_warning(
                event="history_sync_fetch_failed",
                conversation_id=conversation_id,
                error=exc.detail,
            )
            return
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            log_warning(
                event="history_sync_fetch_network_error",
                conversation_id=conversation_id,
                error=str(exc),
            )
            return
        pages.append(list(response.messages))
        if not response.has_more or response.next_cursor is None:
            break
        before_id = response.next_cursor

    my_id = user_id or runtime.username
    for page in reversed(pages):
        for envelope in reversed(page):
            if envelope.sender_id == my_id:
                continue
            await process_fetched_history_envelope_fn(envelope)


async def process_fetched_history_envelope(
    *,
    runtime: ClientRuntime,
    user_id: str | None,
    envelope: MessageEnvelope,
    peer_usernames: dict[str, str],
    persist_sessions: Callable[[], None],
    send_delivery_ack_fn: Callable[[str, str], Awaitable[None]],
    save_message_fn: Callable[..., Awaitable[None]] = save_message,
    upsert_conversation_fn: Callable[..., Awaitable[None]] = upsert_conversation,
    validate_decode_and_bind_peer_bundle_fn: Callable[..., Any] = (
        validate_decode_and_bind_peer_bundle
    ),
    derive_session_key_as_responder_fn: Callable[..., Any] = derive_session_key_as_responder,
    derive_ratchet_chains_fn: Callable[..., Any] = derive_ratchet_chains,
    decrypt_envelope_fn: Callable[..., str] = decrypt_envelope,
    check_and_update_verified_peer_bundle_fn: Callable[..., Any] = (
        check_and_update_verified_peer_bundle
    ),
    log_warning: Callable[..., None] = lambda **_kwargs: None,
    log_invalid_peer_bundle_fn: Callable[..., None] = lambda **_kwargs: None,
) -> None:
    if runtime.client is None:
        return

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
            log_warning(
                event="history_sync_session_unavailable",
                conversation_id=conv_id,
                message_id=envelope.id,
            )
            return

        peer_username = peer_usernames.get(peer_id)
        if peer_username is None:
            log_warning(
                event="history_sync_missing_peer_username",
                conversation_id=conv_id,
                message_id=envelope.id,
                peer_id=peer_id,
            )
            return

        try:
            peer_bundle = await runtime.client.get_keys(peer_username)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            log_warning(
                event="history_sync_get_keys_network_error",
                conversation_id=conv_id,
                message_id=envelope.id,
                peer=peer_username,
                err=str(exc),
            )
            return
        except IMClientError as exc:
            log_warning(
                event="history_sync_get_keys_failed",
                conversation_id=conv_id,
                message_id=envelope.id,
                peer=peer_username,
                err=str(exc),
            )
            return

        try:
            verified_bundle = validate_decode_and_bind_peer_bundle_fn(
                peer_bundle,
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
                event="history_sync_peer_bundle_rejected",
                peer_id=peer_id,
                bundle=peer_bundle,
                exc=exc,
                conversation_id=conv_id,
                message_id=envelope.id,
                peer_username=peer_username,
            )
            return
        except (binascii.Error, ValueError) as exc:
            log_warning(
                event="history_sync_session_bootstrap_failed",
                conversation_id=conv_id,
                message_id=envelope.id,
                error=type(exc).__name__,
            )
            return
        cache = IdentityKeyCache()
        check_and_update_verified_peer_bundle_fn(cache, peer_id, verified_bundle)
        state = SessionState(
            session_key=session_key,
            send_chain=send_chain,
            recv_chain=recv_chain,
            replay_protector=ReplayProtector(),
            identity_key_cache=cache,
        )
        runtime.sessions[conv_id] = state
        persist_sessions()

    try:
        plaintext = decrypt_envelope_fn(
            recv_chain=state.recv_chain,
            envelope=envelope,
            replay_protector=state.replay_protector,
        )
    except SecurityError as exc:
        log_warning(
            event="history_sync_message_rejected",
            conversation_id=conv_id,
            message_id=envelope.id,
            error=type(exc).__name__,
        )
        return
    except ValueError as exc:
        log_warning(
            event="history_sync_message_malformed",
            conversation_id=conv_id,
            message_id=envelope.id,
            err=str(exc),
        )
        return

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
            delivery_status="delivered",
        )
    except (LocalStorageSecurityError, SecurityError) as exc:
        log_warning(
            event="history_sync_store_failed",
            conversation_id=conv_id,
            message_id=envelope.id,
            error=type(exc).__name__,
        )
        return

    persist_sessions()
    await upsert_conversation_fn(
        id=conv_id,
        peer_id=peer_id,
        peer_username=peer_usernames.get(peer_id, peer_id),
        last_message_at=envelope.sent_at,
        unread_count=0,
    )
    await send_delivery_ack_fn(envelope.id, conv_id)


def map_send_message_result(
    result: SendMessageSucceeded | SendMessageBlocked | NetworkFailure | ServerFailure,
    *,
    build_screen_state: Callable[..., UIScreenState],
    local_security_banner: Callable[[str], UIBanner],
    server_error_banner: Callable[[str], UIBanner],
    network_unavailable_banner: UIBanner,
) -> SendResult:
    if isinstance(result, SendMessageSucceeded):
        return SendResult(ok=True, state=build_screen_state("ok"), sent_at=result.sent_at)
    if isinstance(result, SendMessageBlocked):
        return SendResult(
            ok=False,
            state=build_screen_state(
                "blocked",
                local_security_banner(result.reason.message),
                disabled_actions=("send",) if result.disable_send else (),
            ),
            sent_at=result.sent_at,
        )
    if isinstance(result, NetworkFailure):
        return SendResult(
            ok=False,
            state=build_screen_state("error", network_unavailable_banner),
        )
    return SendResult(
        ok=False,
        state=build_screen_state("error", server_error_banner(result.message)),
    )


async def send_message_state(
    *,
    runtime: ClientRuntime,
    user_id: str | None,
    peer_usernames: dict[str, str],
    ttl_settings: dict[str, int | None],
    persist_sessions: Callable[[], None],
    conversation_id: str,
    peer_id: str,
    plaintext: str,
    ensure_session_fn: Callable[[SendMessageContext, str, str], Awaitable[Any]],
    build_screen_state: Callable[..., UIScreenState],
    local_security_banner: Callable[[str], UIBanner],
    server_error_banner: Callable[[str], UIBanner],
    network_unavailable_banner: UIBanner,
    log_warning: Callable[..., None],
    build_and_encrypt_fn: Callable[..., Any] = build_and_encrypt,
    save_message_fn: Callable[..., Awaitable[None]] = save_message,
    upsert_conversation_fn: Callable[..., Awaitable[None]] = upsert_conversation,
    execute_send_message_fn: Callable[..., Awaitable[Any]] = execute_send_message,
) -> SendResult:
    context = build_send_message_context(
        runtime=runtime,
        user_id=user_id,
        peer_usernames=peer_usernames,
        ttl_settings=ttl_settings,
        persist_sessions=persist_sessions,
    )
    result = await execute_send_message_fn(
        context,
        conversation_id=conversation_id,
        peer_id=peer_id,
        plaintext=plaintext,
        ensure_session_fn=ensure_session_fn,
        build_and_encrypt_fn=build_and_encrypt_fn,
        save_message_fn=save_message_fn,
        upsert_conversation_fn=upsert_conversation_fn,
    )
    if isinstance(result, SendMessageBlocked):
        log_warning(
            event="send_message_blocked",
            conversation_id=conversation_id,
            peer_id=peer_id,
            error=result.reason.code,
        )
    return map_send_message_result(
        result,
        build_screen_state=build_screen_state,
        local_security_banner=local_security_banner,
        server_error_banner=server_error_banner,
        network_unavailable_banner=network_unavailable_banner,
    )


async def process_outgoing_message(
    *,
    conversation_id: str,
    peer_id: str,
    plaintext: str,
    current_user_id: str,
    ttl_seconds: int | None,
    send_message_state_fn: Callable[..., Awaitable[SendResult]],
    build_screen_state: Callable[..., UIScreenState],
    map_exception_to_banner_fn: Callable[[Exception], UIBanner],
) -> OutgoingMessageProjection:
    try:
        result = await send_message_state_fn(
            conversation_id=conversation_id,
            peer_id=peer_id,
            plaintext=plaintext,
        )
    except IMClientError as exc:
        result = SendResult(
            ok=False,
            state=build_screen_state(
                "error",
                map_exception_to_banner_fn(exc),
            ),
        )

    return OutgoingMessageProjection(
        result=result,
        append_to_chat=(result.ok and result.sent_at is not None),
        author_id=current_user_id,
        plaintext=plaintext,
        sent_at=result.sent_at,
        ttl_seconds=ttl_seconds,
    )


__all__ = [
    "OutgoingMessageProjection",
    "build_conversation_summaries",
    "build_send_message_context",
    "load_chat_history_state",
    "map_send_message_result",
    "process_fetched_history_envelope",
    "process_outgoing_message",
    "send_message_state",
    "sync_chat_history_from_server",
    "trust_state_to_view_model",
    "trust_view_model_with_fingerprint",
]
