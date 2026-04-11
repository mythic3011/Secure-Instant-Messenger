from __future__ import annotations

import inspect
from typing import Any, cast

import httpx
import pytest

from client.api.client import IMClientError
from client.application.register import (
    RegistrationFailed,
    RegistrationSucceeded,
    register_account,
)
from tests.secrets import TEST_ACCOUNT_PASSWORD


def test_register_feature_module_owns_public_symbols() -> None:
    register_module = inspect.getmodule(register_account)
    succeeded_module = inspect.getmodule(RegistrationSucceeded)
    failed_module = inspect.getmodule(RegistrationFailed)

    assert register_module is not None
    assert succeeded_module is not None
    assert failed_module is not None
    assert register_module.__name__ == "client.application.register"
    assert succeeded_module.__name__ == "client.application.register"
    assert failed_module.__name__ == "client.application.register"


class _FakeIdentityKeypair:
    def public_b64(self) -> str:
        return "identity-b64"


class _FakeDHKeypair:
    def public_b64(self) -> str:
        return "dh-b64"


class _FakeClient:
    def __init__(
        self,
        response: object | None = None,
        exc: Exception | None = None,
        **_kwargs: object,
    ) -> None:
        self._response = response
        self._exc = exc

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def register(self, _body: object) -> object:
        if self._exc is not None:
            raise self._exc
        return self._response


@pytest.mark.asyncio
async def test_register_account_persists_keystore_on_success() -> None:
    saved: list[tuple[str, str, object]] = []

    result = await register_account(
        server_url="https://example.test",
        username="alice",
        password=TEST_ACCOUNT_PASSWORD,
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        client_factory=lambda *_args, **_kwargs: cast(
            Any,
            _FakeClient(
                response=type("_Response", (), {"totp_provisioning_uri": "otpauth://example"})()
            ),
        ),
        identity_keypair_factory=cast(Any, _FakeIdentityKeypair),
        dh_keypair_factory=cast(Any, _FakeDHKeypair),
        make_key_signature_fn=lambda *_args: b"sig",
        save_keystore_fn=lambda username, password, local_keys: saved.append(
            (username, password, local_keys)
        ),
    )

    assert result == RegistrationSucceeded(totp_provisioning_uri="otpauth://example")
    assert len(saved) == 1
    assert saved[0][0] == "alice"
    assert saved[0][1] == TEST_ACCOUNT_PASSWORD


@pytest.mark.asyncio
async def test_register_account_returns_network_failure_message() -> None:
    result = await register_account(
        server_url="https://example.test",
        username="alice",
        password=TEST_ACCOUNT_PASSWORD,
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        client_factory=lambda *_args, **_kwargs: cast(
            Any, _FakeClient(exc=httpx.ConnectError("offline"))
        ),
        identity_keypair_factory=cast(Any, _FakeIdentityKeypair),
        dh_keypair_factory=cast(Any, _FakeDHKeypair),
        make_key_signature_fn=lambda *_args: b"sig",
    )

    assert result == RegistrationFailed(
        message="Cannot reach server — is it running? (ConnectError)"
    )


@pytest.mark.asyncio
async def test_register_account_returns_server_failure_message() -> None:
    result = await register_account(
        server_url="https://example.test",
        username="alice",
        password=TEST_ACCOUNT_PASSWORD,
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        client_factory=lambda *_args, **_kwargs: cast(
            Any, _FakeClient(exc=IMClientError(409, '{"detail":"Still pending"}'))
        ),
        identity_keypair_factory=cast(Any, _FakeIdentityKeypair),
        dh_keypair_factory=cast(Any, _FakeDHKeypair),
        make_key_signature_fn=lambda *_args: b"sig",
    )

    assert result == RegistrationFailed(message="Registration failed: Still pending")


@pytest.mark.asyncio
async def test_register_account_normalizes_validation_message() -> None:
    invalid_password = "".join(["s", "h", "o", "r", "t"])

    result = await register_account(
        server_url="https://example.test",
        username="alice",
        password=invalid_password,
        verify_tls=True,
        ca_cert=None,
        pin_sha256=None,
        client_factory=lambda *_args, **_kwargs: cast(Any, _FakeClient()),
        identity_keypair_factory=cast(Any, _FakeIdentityKeypair),
        dh_keypair_factory=cast(Any, _FakeDHKeypair),
        make_key_signature_fn=lambda *_args: b"sig",
        clean_validation_error_message_fn=lambda message: f"clean:{message}",
    )

    assert result != RegistrationSucceeded(totp_provisioning_uri="unused")
    assert isinstance(result, RegistrationFailed)
    assert result.message.startswith("Registration failed: clean:")


@pytest.mark.asyncio
async def test_register_account_reraises_unexpected_exception() -> None:
    with pytest.raises(RuntimeError, match="unexpected register bug"):
        await register_account(
            server_url="https://example.test",
            username="alice",
            password=TEST_ACCOUNT_PASSWORD,
            verify_tls=True,
            ca_cert=None,
            pin_sha256=None,
            client_factory=lambda *_args, **_kwargs: cast(
                Any, _FakeClient(exc=RuntimeError("unexpected register bug"))
            ),
            identity_keypair_factory=cast(Any, _FakeIdentityKeypair),
            dh_keypair_factory=cast(Any, _FakeDHKeypair),
            make_key_signature_fn=lambda *_args: b"sig",
        )
