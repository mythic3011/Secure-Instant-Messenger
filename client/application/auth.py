from __future__ import annotations

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import structlog

from client.api.client import IMClient, IMClientError
from client.application.runtime import ClientRuntime
from client.crypto.storage import (
    SessionState,
    _derive_storage_key,
    keystore_exists,
    load_keystore,
    load_sessions,
)
from client.state.store import init_store, set_storage_key, sweep_expired
from client.use_cases.login import (
    LoginContext,
    LoginFailed,
    execute_login_handshake,
)

log = structlog.get_logger()


@dataclass(frozen=True)
class AuthenticatedSession:
    password: str
    user_id: str


async def ignore_websocket_messages(_payload: dict[Any, Any]) -> None:
    return None


def derive_and_set_storage_key(username: str, password: str) -> None:
    keystore_path = Path.home() / ".comp3334im" / username / "keystore.json"
    keystore_data = json.loads(keystore_path.read_text())
    salt = base64.b64decode(keystore_data["argon2_salt_b64"])
    storage_key = _derive_storage_key(password, salt)
    set_storage_key(storage_key)


def rehydrate_outbound_counters(sessions: dict[str, SessionState]) -> dict[str, int]:
    return {
        conversation_id: state.next_outbound_counter for conversation_id, state in sessions.items()
    }


def build_default_login_context(
    *,
    server_url: str,
    verify_tls: bool,
    ca_cert: str | None,
    pin_sha256: str | None,
    on_ws_message: Callable[[dict[Any, Any]], Any] = ignore_websocket_messages,
    client_factory: Callable[..., Any] = IMClient,
    keystore_exists_fn: Callable[[str], bool] = keystore_exists,
    load_keystore_fn: Callable[[str, str], Any] = load_keystore,
    derive_storage_key_fn: Callable[[str, str], None] = derive_and_set_storage_key,
    init_store_fn: Callable[[str], Any] = init_store,
    sweep_expired_fn: Callable[[], Any] = sweep_expired,
    load_sessions_fn: Callable[[str, str], dict[str, Any]] = load_sessions,
) -> LoginContext:
    return LoginContext(
        server_url=server_url,
        verify_tls=verify_tls,
        ca_cert=ca_cert,
        pin_sha256=pin_sha256,
        on_ws_message=on_ws_message,
        client_factory=client_factory,
        keystore_exists_fn=keystore_exists_fn,
        load_keystore_fn=load_keystore_fn,
        derive_storage_key_fn=derive_storage_key_fn,
        init_store_fn=init_store_fn,
        sweep_expired_fn=sweep_expired_fn,
        load_sessions_fn=load_sessions_fn,
    )


async def login_into_runtime(
    *,
    runtime: ClientRuntime,
    context: LoginContext,
    username: str,
    password: str,
    totp_code: str,
    rehydrate_outbound_counters: Callable[[dict[str, Any]], dict[str, int]],
    execute_login_handshake_fn: Callable[..., Any] = execute_login_handshake,
) -> LoginFailed | AuthenticatedSession:
    result = await execute_login_handshake_fn(
        context,
        username=username,
        password=password,
        totp_code=totp_code,
    )
    if isinstance(result, LoginFailed):
        runtime.client = None
        return result

    runtime.client = result.client
    runtime.username = result.username
    runtime.local_keys = result.local_keys
    runtime.sessions = result.sessions
    runtime.counters = rehydrate_outbound_counters(result.sessions)
    return AuthenticatedSession(password=result.password, user_id=result.user_id)


async def logout_from_runtime(
    *,
    runtime: ClientRuntime,
    persist_sessions: Callable[[], None],
) -> None:
    client = runtime.client
    if client is None:
        return

    try:
        await client.logout()
    except (IMClientError, httpx.HTTPError) as exc:
        log.warning("logout_failed", err=str(exc))
    except Exception as exc:
        log.exception("logout_unexpected", err=str(exc))
        raise
    finally:
        persist_sessions()
        await client.__aexit__(None, None, None)
        runtime.reset_for_logout()


__all__ = [
    "AuthenticatedSession",
    "build_default_login_context",
    "derive_and_set_storage_key",
    "ignore_websocket_messages",
    "login_into_runtime",
    "logout_from_runtime",
    "rehydrate_outbound_counters",
]
