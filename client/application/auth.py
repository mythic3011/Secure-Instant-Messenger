from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from client.api.client import IMClientError
from client.application.runtime import ClientRuntime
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
    "login_into_runtime",
    "logout_from_runtime",
]
