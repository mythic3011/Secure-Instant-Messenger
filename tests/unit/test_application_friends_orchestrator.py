from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from client.application.friends_orchestrator import (
    handle_friend_request_action,
    handle_friend_request_push,
    load_pending_requests_state,
    send_friend_request_state,
)
from client.use_cases.friends import (
    FriendRequestHandled,
    FriendRequestSent,
    FriendsContext,
    NetworkFailure,
    PendingRequestsLoaded,
    ServerFailure,
)
from shared.protocol import FriendRequestPushPayload, FriendRequestStatus


def _context() -> FriendsContext:
    return FriendsContext(client=None)


@pytest.mark.asyncio
async def test_handle_friend_request_action_refreshes_only_on_accept_success() -> None:
    refreshed: list[str] = []

    async def _execute_handle_friend_request(*_args: Any, **_kwargs: Any) -> FriendRequestHandled:
        return FriendRequestHandled(
            requests=[],
            status_message="Friend request accepted.",
        )

    result = await handle_friend_request_action(
        context=_context(),
        request_id="req-1",
        action="accept",
        refresh_open_conversation_lists_fn=lambda: _record_refresh(refreshed),
        execute_handle_friend_request_fn=_execute_handle_friend_request,
    )

    assert isinstance(result, FriendRequestHandled)
    assert refreshed == ["refresh"]


@pytest.mark.asyncio
async def test_load_pending_requests_state_returns_use_case_result() -> None:
    expected = PendingRequestsLoaded(requests=[{"id": "r1", "sender_name": "bob"}])

    async def _execute_load_pending_requests(*_args: Any, **_kwargs: Any) -> PendingRequestsLoaded:
        return expected

    result = await load_pending_requests_state(
        context=_context(),
        execute_load_pending_requests_fn=_execute_load_pending_requests,
    )

    assert result == expected


@pytest.mark.asyncio
async def test_send_friend_request_state_returns_use_case_result() -> None:
    expected = FriendRequestSent(status_message="Request sent to bob.")

    async def _execute_send_friend_request(*_args: Any, **_kwargs: Any) -> FriendRequestSent:
        return expected

    result = await send_friend_request_state(
        context=_context(),
        username="bob",
        execute_send_friend_request_fn=_execute_send_friend_request,
    )

    assert result == expected


@pytest.mark.asyncio
async def test_handle_friend_request_action_does_not_refresh_on_failure() -> None:
    refreshed: list[str] = []

    async def _execute_handle_friend_request(*_args: Any, **_kwargs: Any) -> NetworkFailure:
        return NetworkFailure(message="offline")

    result = await handle_friend_request_action(
        context=_context(),
        request_id="req-1",
        action="accept",
        refresh_open_conversation_lists_fn=lambda: _record_refresh(refreshed),
        execute_handle_friend_request_fn=_execute_handle_friend_request,
    )

    assert result == NetworkFailure(message="offline")
    assert refreshed == []


@pytest.mark.asyncio
async def test_handle_friend_request_action_does_not_refresh_on_decline() -> None:
    refreshed: list[str] = []

    async def _execute_handle_friend_request(*_args: Any, **_kwargs: Any) -> FriendRequestHandled:
        return FriendRequestHandled(
            requests=[],
            status_message="Friend request declined.",
        )

    result = await handle_friend_request_action(
        context=_context(),
        request_id="req-1",
        action="decline",
        refresh_open_conversation_lists_fn=lambda: _record_refresh(refreshed),
        execute_handle_friend_request_fn=_execute_handle_friend_request,
    )

    assert isinstance(result, FriendRequestHandled)
    assert refreshed == []


@pytest.mark.asyncio
async def test_handle_friend_request_push_refreshes_on_accepted_event() -> None:
    refreshed: list[str] = []

    await handle_friend_request_push(
        payload={
            "event": FriendRequestStatus.ACCEPTED.value,
            "request_id": "req-1",
            "sender_id": "alice-id",
            "recipient_id": "bob-id",
            "conversation_id": "conv-1",
        },
        refresh_open_conversation_lists_fn=lambda: _record_refresh(refreshed),
        model_validate_fn=FriendRequestPushPayload.model_validate,
        log_warning=lambda **_kwargs: None,
    )

    assert refreshed == ["refresh"]


@pytest.mark.asyncio
async def test_handle_friend_request_push_ignores_non_accepted_event() -> None:
    refreshed: list[str] = []

    await handle_friend_request_push(
        payload={
            "event": FriendRequestStatus.PENDING.value,
            "request_id": "req-1",
            "sender_id": "alice-id",
            "recipient_id": "bob-id",
        },
        refresh_open_conversation_lists_fn=lambda: _record_refresh(refreshed),
        model_validate_fn=FriendRequestPushPayload.model_validate,
        log_warning=lambda **_kwargs: None,
    )

    assert refreshed == []


@pytest.mark.asyncio
async def test_handle_friend_request_push_logs_invalid_payload() -> None:
    warnings: list[dict[str, object]] = []

    def _raise_validation(_payload: dict[str, Any]) -> FriendRequestPushPayload:
        raise ValidationError.from_exception_data(
            "FriendRequestPushPayload",
            [],
        )

    await handle_friend_request_push(
        payload={"event": "bad"},
        refresh_open_conversation_lists_fn=lambda: _record_refresh([]),
        model_validate_fn=_raise_validation,
        log_warning=lambda **kwargs: warnings.append(kwargs),
    )

    assert warnings
    assert warnings[0]["event"] == "friend_request_push_invalid"


@pytest.mark.asyncio
async def test_send_friend_request_state_preserves_failure_result() -> None:
    expected = ServerFailure(message="Friend requests are unavailable.")

    async def _execute_send_friend_request(*_args: Any, **_kwargs: Any) -> ServerFailure:
        return expected

    result = await send_friend_request_state(
        context=_context(),
        username="bob",
        execute_send_friend_request_fn=_execute_send_friend_request,
    )

    assert result == expected


async def _record_refresh(target: list[str]) -> None:
    target.append("refresh")
