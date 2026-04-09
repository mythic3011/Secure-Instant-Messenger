from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import ValidationError

from client.use_cases.friends import (
    FriendAction,
    FriendRequestHandled,
    FriendsContext,
    HandleFriendRequestResult,
    LoadPendingResult,
    SendFriendRequestResult,
    execute_handle_friend_request,
    execute_load_pending_requests,
    execute_send_friend_request,
)
from shared.protocol import FriendRequestPushPayload, FriendRequestStatus


async def load_pending_requests_state(
    *,
    context: FriendsContext,
    execute_load_pending_requests_fn: Callable[..., Awaitable[LoadPendingResult]] = (
        execute_load_pending_requests
    ),
) -> LoadPendingResult:
    return await execute_load_pending_requests_fn(context)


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
