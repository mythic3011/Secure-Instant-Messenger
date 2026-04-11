from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any, cast

import pytest

from client.api.client import IMClientError
from client.application.auth import (
    AuthenticatedSession,
    login_into_runtime,
    logout_from_runtime,
)
from client.application.runtime import ClientRuntime
from client.use_cases.login import LoginContext, LoginFailed, LoginSucceeded
from tests.secrets import TEST_ACCOUNT_PASSWORD


def test_auth_feature_module_owns_public_symbols() -> None:
    auth_session_module = inspect.getmodule(AuthenticatedSession)
    login_module = inspect.getmodule(login_into_runtime)
    logout_module = inspect.getmodule(logout_from_runtime)

    assert auth_session_module is not None
    assert login_module is not None
    assert logout_module is not None
    assert auth_session_module.__name__ == "client.application.auth"
    assert login_module.__name__ == "client.application.auth"
    assert logout_module.__name__ == "client.application.auth"


async def _on_ws_message(_payload: dict[Any, Any]) -> None:
    return None


def _login_context() -> LoginContext:
    return LoginContext(
        server_url="https://example.test",
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        on_ws_message=_on_ws_message,
        client_factory=lambda **_kwargs: cast(Any, object()),
        keystore_exists_fn=lambda _username: True,
        load_keystore_fn=lambda *_args, **_kwargs: object(),
        derive_storage_key_fn=lambda *_args, **_kwargs: None,
        init_store_fn=lambda *_args, **_kwargs: _async_noop(),
        sweep_expired_fn=lambda: _async_noop(),
        load_sessions_fn=lambda *_args, **_kwargs: {},
    )


@pytest.mark.asyncio
async def test_login_into_runtime_hydrates_runtime_state() -> None:
    runtime = ClientRuntime()
    fake_client = cast(Any, object())
    sessions = {
        "conv-1": SimpleNamespace(next_outbound_counter=3),
        "conv-2": SimpleNamespace(next_outbound_counter=0),
    }

    async def _execute_login_handshake(*_args: Any, **_kwargs: Any) -> LoginSucceeded:
        return LoginSucceeded(
            client=fake_client,
            username="alice",
            password=TEST_ACCOUNT_PASSWORD,
            user_id="alice-id",
            local_keys=cast(Any, object()),
            sessions=cast(Any, sessions),
        )

    result = await login_into_runtime(
        runtime=runtime,
        context=_login_context(),
        username="alice",
        password=TEST_ACCOUNT_PASSWORD,
        totp_code="123456",
        rehydrate_outbound_counters=lambda state: {
            conversation_id: session.next_outbound_counter
            for conversation_id, session in state.items()
        },
        execute_login_handshake_fn=_execute_login_handshake,
    )

    assert result == AuthenticatedSession(password=TEST_ACCOUNT_PASSWORD, user_id="alice-id")
    assert runtime.client is fake_client
    assert runtime.username == "alice"
    assert runtime.local_keys is not None
    assert runtime.sessions is sessions
    assert runtime.counters == {"conv-1": 3, "conv-2": 0}


@pytest.mark.asyncio
async def test_login_into_runtime_returns_failure_without_hydrating_runtime() -> None:
    runtime = ClientRuntime(username="prefill")

    async def _execute_login_handshake(*_args: Any, **_kwargs: Any) -> LoginFailed:
        return LoginFailed(message="Login failed")

    result = await login_into_runtime(
        runtime=runtime,
        context=_login_context(),
        username="alice",
        password=TEST_ACCOUNT_PASSWORD,
        totp_code="123456",
        rehydrate_outbound_counters=lambda _state: {"unexpected": 1},
        execute_login_handshake_fn=_execute_login_handshake,
    )

    assert result == LoginFailed(message="Login failed")
    assert runtime.username == "prefill"
    assert runtime.client is None
    assert runtime.local_keys is None
    assert runtime.sessions == {}
    assert runtime.counters == {}


@pytest.mark.asyncio
async def test_logout_from_runtime_resets_runtime_after_expected_logout_error() -> None:
    exited: list[tuple[object, ...]] = []

    async def _logout() -> None:
        raise IMClientError(500, '{"detail":"boom"}')

    async def _aexit(*args: object) -> None:
        exited.append(args)

    runtime = ClientRuntime(
        username="alice",
        client=cast(Any, SimpleNamespace(logout=_logout, __aexit__=_aexit)),
        local_keys=cast(Any, object()),
        sessions={"conv-1": cast(Any, object())},
        counters={"conv-1": 3},
    )
    persisted: list[str] = []

    await logout_from_runtime(runtime=runtime, persist_sessions=lambda: persisted.append("persist"))

    assert persisted == ["persist"]
    assert exited == [(None, None, None)]
    assert runtime.username == ""
    assert runtime.client is None
    assert runtime.local_keys is None
    assert runtime.sessions == {}
    assert runtime.counters == {}


async def _async_noop(*_args: Any, **_kwargs: Any) -> None:
    return None
