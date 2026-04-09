from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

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
