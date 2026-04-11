from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError

from client.use_cases.friends import (
    FriendAction,
    FriendRequestHandled,
    FriendRequestSent,
    FriendsContext,
    HandleFriendRequestResult,
    LoadPendingResult,
    PendingRequestsLoaded,
    SendFriendRequestResult,
    execute_handle_friend_request,
    execute_load_pending_requests,
    execute_send_friend_request,
)
from shared.protocol import FriendRequestPushPayload, FriendRequestStatus


@dataclass(frozen=True)
class PendingRequestsProjection:
    requests: list[dict[str, Any]] | None
    error_message: str | None
    warning_event: str | None = None
    warning_message: str | None = None


@dataclass(frozen=True)
class FriendRequestSendProjection:
    status_message: str | None
    error_message: str | None
    warning_event: str | None = None
    warning_message: str | None = None
    warning_username: str | None = None


@dataclass(frozen=True)
class FriendRequestActionProjection:
    requests: list[dict[str, Any]] | None
    status_message: str | None
    error_message: str | None
    warning_event: str | None = None
    warning_message: str | None = None
    warning_request_id: str | None = None


async def load_pending_requests_state(
    *,
    context: FriendsContext,
    execute_load_pending_requests_fn: Callable[..., Awaitable[LoadPendingResult]] = (
        execute_load_pending_requests
    ),
) -> LoadPendingResult:
    return await execute_load_pending_requests_fn(context)


async def process_pending_requests(
    *,
    context: FriendsContext,
    execute_load_pending_requests_fn: Callable[..., Awaitable[LoadPendingResult]] = (
        execute_load_pending_requests
    ),
) -> PendingRequestsProjection:
    result = await load_pending_requests_state(
        context=context,
        execute_load_pending_requests_fn=execute_load_pending_requests_fn,
    )
    if isinstance(result, PendingRequestsLoaded):
        return PendingRequestsProjection(
            requests=result.requests,
            error_message=None,
        )
    return PendingRequestsProjection(
        requests=None,
        error_message=result.message,
        warning_event="friends_pending_load_failed",
        warning_message=result.message,
    )


async def send_friend_request_state(
    *,
    context: FriendsContext,
    username: str,
    execute_send_friend_request_fn: Callable[..., Awaitable[SendFriendRequestResult]] = (
        execute_send_friend_request
    ),
) -> SendFriendRequestResult:
    return await execute_send_friend_request_fn(
        context,
        username=username,
    )


async def process_send_friend_request(
    *,
    context: FriendsContext,
    username: str,
    execute_send_friend_request_fn: Callable[..., Awaitable[SendFriendRequestResult]] = (
        execute_send_friend_request
    ),
) -> FriendRequestSendProjection:
    result = await send_friend_request_state(
        context=context,
        username=username,
        execute_send_friend_request_fn=execute_send_friend_request_fn,
    )
    if isinstance(result, FriendRequestSent):
        return FriendRequestSendProjection(
            status_message=result.status_message,
            error_message=None,
        )
    return FriendRequestSendProjection(
        status_message=None,
        error_message=result.message,
        warning_event="friend_request_send_failed",
        warning_message=result.message,
        warning_username=username,
    )


async def handle_friend_request_action(
    *,
    context: FriendsContext,
    request_id: str,
    action: FriendAction,
    refresh_open_conversation_lists_fn: Callable[[], Awaitable[None]],
    execute_handle_friend_request_fn: Callable[..., Awaitable[HandleFriendRequestResult]] = (
        execute_handle_friend_request
    ),
) -> HandleFriendRequestResult:
    result = await execute_handle_friend_request_fn(
        context,
        request_id=request_id,
        action=action,
    )
    if action == "accept" and isinstance(result, FriendRequestHandled):
        await refresh_open_conversation_lists_fn()
    return result


async def process_friend_request_action(
    *,
    context: FriendsContext,
    request_id: str,
    action: FriendAction,
    refresh_open_conversation_lists_fn: Callable[[], Awaitable[None]],
    execute_handle_friend_request_fn: Callable[..., Awaitable[HandleFriendRequestResult]] = (
        execute_handle_friend_request
    ),
) -> FriendRequestActionProjection:
    result = await handle_friend_request_action(
        context=context,
        request_id=request_id,
        action=action,
        refresh_open_conversation_lists_fn=refresh_open_conversation_lists_fn,
        execute_handle_friend_request_fn=execute_handle_friend_request_fn,
    )
    if isinstance(result, FriendRequestHandled):
        return FriendRequestActionProjection(
            requests=result.requests,
            status_message=result.status_message,
            error_message=None,
        )
    return FriendRequestActionProjection(
        requests=None,
        status_message=None,
        error_message=result.message,
        warning_event=f"friend_request_{action}_failed",
        warning_message=result.message,
        warning_request_id=request_id,
    )


async def handle_friend_request_push(
    *,
    payload: dict[str, Any],
    refresh_open_conversation_lists_fn: Callable[[], Awaitable[None]],
    model_validate_fn: Callable[[dict[str, Any]], FriendRequestPushPayload],
    log_warning: Callable[..., None],
) -> None:
    try:
        push = model_validate_fn(payload)
    except ValidationError as exc:
        log_warning(event="friend_request_push_invalid", err=str(exc))
        return

    if push.event != FriendRequestStatus.ACCEPTED:
        return

    await refresh_open_conversation_lists_fn()


__all__ = [
    "FriendRequestActionProjection",
    "FriendRequestSendProjection",
    "PendingRequestsProjection",
    "handle_friend_request_action",
    "handle_friend_request_push",
    "load_pending_requests_state",
    "process_friend_request_action",
    "process_pending_requests",
    "process_send_friend_request",
    "send_friend_request_state",
]
