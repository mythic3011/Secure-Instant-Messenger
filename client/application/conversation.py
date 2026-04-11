from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from client.api.client import IMClientError
from client.application.runtime import ClientRuntime
from client.use_cases.open_conversation import (
    OpenConversationContext,
    OpenConversationResult,
    execute_open_conversation,
)


@dataclass(frozen=True)
class ConversationSelection:
    conversation_id: str
    peer_id: str
    peer_username: str


@dataclass(frozen=True)
class OpenConversationRoute:
    conversation_id: str
    peer_id: str
    peer_username: str
    my_user_id: str


@dataclass(frozen=True)
class OpenConversationTransition:
    route: OpenConversationRoute
    result: OpenConversationResult


@dataclass(frozen=True)
class ConversationListProjection:
    conversations: list[dict[str, Any]]
    peer_usernames: dict[str, str]


async def sync_conversations_from_server(
    *,
    runtime: ClientRuntime,
    log_warning: Callable[..., None],
    upsert_conversation_fn: Callable[..., Awaitable[None]],
) -> None:
    if runtime.client is None:
        return

    try:
        response = await runtime.client.list_conversations()
    except IMClientError as exc:
        log_warning(event="list_conversations_failed", err=exc.detail)
        return
    except (httpx.ConnectError, httpx.TimeoutException, httpx.NetworkError) as exc:
        log_warning(event="list_conversations_network_error", err=str(exc))
        return

    for conversation in response.conversations:
        await upsert_conversation_fn(
            id=conversation.id,
            peer_id=conversation.peer_id,
            peer_username=conversation.peer_username,
            last_message_at=conversation.last_message_at,
            unread_count=conversation.unread_count,
        )


async def load_conversation_list_projection(
    *,
    runtime: ClientRuntime,
    log_warning: Callable[..., None],
    upsert_conversation_fn: Callable[..., Awaitable[None]],
    get_conversations_fn: Callable[[], Awaitable[list[dict[str, Any]]]],
) -> ConversationListProjection:
    await sync_conversations_from_server(
        runtime=runtime,
        log_warning=log_warning,
        upsert_conversation_fn=upsert_conversation_fn,
    )
    conversations = await get_conversations_fn()
    return ConversationListProjection(
        conversations=conversations,
        peer_usernames={
            conversation["peer_id"]: conversation["peer_username"] for conversation in conversations
        },
    )


async def open_conversation_transition(
    *,
    runtime: ClientRuntime,
    user_id: str | None,
    peer_usernames: dict[str, str],
    selection: ConversationSelection,
    reset_unread_fn: Callable[[str], Awaitable[None]],
    execute_open_conversation_fn=execute_open_conversation,
) -> OpenConversationTransition:
    peer_usernames[selection.peer_id] = selection.peer_username
    result = await execute_open_conversation_fn(
        OpenConversationContext(
            client=runtime.client,
            reset_unread_fn=reset_unread_fn,
        ),
        conversation_id=selection.conversation_id,
    )
    return OpenConversationTransition(
        route=OpenConversationRoute(
            conversation_id=selection.conversation_id,
            peer_id=selection.peer_id,
            peer_username=selection.peer_username,
            my_user_id=user_id or runtime.username,
        ),
        result=result,
    )


__all__ = [
    "ConversationListProjection",
    "ConversationSelection",
    "OpenConversationRoute",
    "OpenConversationTransition",
    "load_conversation_list_projection",
    "open_conversation_transition",
    "sync_conversations_from_server",
]
