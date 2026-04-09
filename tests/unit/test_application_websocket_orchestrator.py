from __future__ import annotations

from typing import Any, cast

import httpx
import pytest

from client.api.client import IMClientError
from client.application.runtime import ClientRuntime
from client.application.websocket_orchestrator import (
    apply_delivery_ack,
    send_delivery_ack,
)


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
