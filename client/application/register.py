from __future__ import annotations

import base64
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from pydantic import ValidationError

from client.api.client import IMClient, IMClientError
from client.crypto.session import DHKeypair, IdentityKeypair, make_key_signature
from client.crypto.storage import LocalKeys
from shared.protocol import RegisterRequest


@dataclass(frozen=True)
class RegistrationSucceeded:
    totp_provisioning_uri: str


@dataclass(frozen=True)
class RegistrationFailed:
    message: str


async def register_account(
    *,
    server_url: str,
    username: str,
    password: str,
    verify_tls: bool,
    ca_cert: str | None,
    pin_sha256: str | None,
    client_factory: Callable[..., IMClient] = IMClient,
    identity_keypair_factory: Callable[[], IdentityKeypair] = IdentityKeypair.generate,
    dh_keypair_factory: Callable[[], DHKeypair] = DHKeypair.generate,
    make_key_signature_fn: Callable[[IdentityKeypair, DHKeypair], bytes] = make_key_signature,
    clean_validation_error_message_fn: Callable[[str], str] = lambda message: message,
    save_keystore_fn: Callable[[str, str, LocalKeys], None] | None = None,
) -> RegistrationSucceeded | RegistrationFailed:
    identity_kp = identity_keypair_factory()
    dh_kp = dh_keypair_factory()
    key_sig = make_key_signature_fn(identity_kp, dh_kp)
    local_keys = LocalKeys(identity_kp=identity_kp, dh_kp=dh_kp, key_sig=key_sig)

    try:
        body = RegisterRequest(
            username=username,
            password=password,
            identity_pub_b64=identity_kp.public_b64(),
            dh_pub_b64=dh_kp.public_b64(),
            key_sig_b64=base64.b64encode(key_sig).decode(),
        )
    except ValidationError as exc:
        return RegistrationFailed(
            message=(
                f"Registration failed: {clean_validation_error_message_fn(exc.errors()[0]['msg'])}"
            )
        )

    client = client_factory(
        server_url,
        verify_tls=verify_tls,
        ca_cert=ca_cert,
        pin_sha256=pin_sha256,
    )
    async with client:
        try:
            response = await client.register(body)
        except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
            return RegistrationFailed(
                message=f"Cannot reach server — is it running? ({type(exc).__name__})"
            )
        except IMClientError as exc:
            return RegistrationFailed(message=f"Registration failed: {exc.detail}")
        except ValidationError as exc:
            return RegistrationFailed(
                message=(
                    "Registration failed: "
                    f"{clean_validation_error_message_fn(exc.errors()[0]['msg'])}"
                )
            )

    if save_keystore_fn is not None:
        save_keystore_fn(username, password, local_keys)

    return RegistrationSucceeded(totp_provisioning_uri=response.totp_provisioning_uri)


__all__ = [
    "RegistrationFailed",
    "RegistrationSucceeded",
    "register_account",
]
