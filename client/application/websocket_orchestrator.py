from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import httpx

from client.api.client import IMClientError
from client.application.runtime import ClientRuntime
from shared.protocol import DeliveryAck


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
