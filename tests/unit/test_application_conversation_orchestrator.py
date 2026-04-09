from __future__ import annotations

from typing import Any, cast

import pytest

from client.application.conversation_orchestrator import (
    ConversationSelection,
    open_conversation_transition,
)
from client.application.runtime import ClientRuntime
from client.use_cases.results import ServerFailure, Success


@pytest.mark.asyncio
async def test_open_conversation_transition_updates_peer_cache_and_returns_route() -> None:
    runtime = ClientRuntime(username="alice", client=cast(Any, object()))
    peer_usernames: dict[str, str] = {}
    unread_resets: list[str] = []

    async def _reset_unread(conversation_id: str) -> None:
        unread_resets.append(conversation_id)

    async def _execute_open_conversation(*_args: Any, **_kwargs: Any) -> Success:
        await _reset_unread("conv-1")
        return Success()

    transition = await open_conversation_transition(
        runtime=runtime,
        user_id="alice-id",
        peer_usernames=peer_usernames,
        selection=ConversationSelection(
            conversation_id="conv-1",
            peer_id="bob-id",
            peer_username="bob",
        ),
        reset_unread_fn=_reset_unread,
        execute_open_conversation_fn=_execute_open_conversation,
    )

    assert transition.result == Success()
    assert transition.route.conversation_id == "conv-1"
    assert transition.route.peer_id == "bob-id"
    assert transition.route.peer_username == "bob"
    assert transition.route.my_user_id == "alice-id"
    assert peer_usernames == {"bob-id": "bob"}
    assert unread_resets == ["conv-1"]


@pytest.mark.asyncio
async def test_open_conversation_transition_falls_back_to_runtime_username() -> None:
    runtime = ClientRuntime(username="alice")
    peer_usernames: dict[str, str] = {}

    async def _reset_unread(_conversation_id: str) -> None:
        return None

    async def _execute_open_conversation(*_args: Any, **_kwargs: Any) -> ServerFailure:
        return ServerFailure(message="mark read failed")

    transition = await open_conversation_transition(
        runtime=runtime,
        user_id=None,
        peer_usernames=peer_usernames,
        selection=ConversationSelection(
            conversation_id="conv-2",
            peer_id="carol-id",
            peer_username="carol",
        ),
        reset_unread_fn=_reset_unread,
        execute_open_conversation_fn=_execute_open_conversation,
    )

    assert transition.result == ServerFailure(message="mark read failed")
    assert transition.route.my_user_id == "alice"
    assert peer_usernames == {"carol-id": "carol"}
