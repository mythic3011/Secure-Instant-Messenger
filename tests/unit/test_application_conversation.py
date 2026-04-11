from __future__ import annotations

from typing import Any, cast

import httpx
import pytest

from client.api.client import IMClientError
from client.application.conversation import (
    ConversationSelection,
    OpenConversationRoute,
    OpenConversationTransition,
    load_conversation_list_projection,
    open_conversation_transition,
    sync_conversations_from_server,
)
from client.application.runtime import ClientRuntime
from client.use_cases.results import ServerFailure, Success


def test_conversation_feature_module_exports_transition_types() -> None:
    route = OpenConversationRoute(
        conversation_id="conv-1",
        peer_id="bob-id",
        peer_username="bob",
        my_user_id="alice-id",
    )
    transition = OpenConversationTransition(route=route, result=Success())

    assert transition.route == route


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


@pytest.mark.asyncio
async def test_sync_conversations_from_server_upserts_remote_rows() -> None:
    runtime = ClientRuntime(
        client=cast(
            Any,
            type(
                "_Client",
                (),
                {
                    "list_conversations": lambda self: _async_value(
                        type(
                            "_Response",
                            (),
                            {
                                "conversations": [
                                    type(
                                        "_Conversation",
                                        (),
                                        {
                                            "id": "conv-1",
                                            "peer_id": "bob-id",
                                            "peer_username": "bob",
                                            "last_message_at": 123,
                                            "unread_count": 2,
                                        },
                                    )()
                                ]
                            },
                        )()
                    )
                },
            )(),
        )
    )
    upserts: list[dict[str, object]] = []
    warnings: list[dict[str, object]] = []

    async def _upsert_conversation(**kwargs: object) -> None:
        upserts.append(cast(dict[str, object], kwargs))

    await sync_conversations_from_server(
        runtime=runtime,
        log_warning=lambda **kwargs: warnings.append(kwargs),
        upsert_conversation_fn=_upsert_conversation,
    )

    assert warnings == []
    assert upserts == [
        {
            "id": "conv-1",
            "peer_id": "bob-id",
            "peer_username": "bob",
            "last_message_at": 123,
            "unread_count": 2,
        }
    ]


@pytest.mark.asyncio
async def test_sync_conversations_from_server_logs_expected_failure() -> None:
    class _Client:
        async def list_conversations(self) -> object:
            raise IMClientError(403, '{"detail":"forbidden"}')

    warnings: list[dict[str, object]] = []

    await sync_conversations_from_server(
        runtime=ClientRuntime(client=cast(Any, _Client())),
        log_warning=lambda **kwargs: warnings.append(kwargs),
        upsert_conversation_fn=_unexpected_upsert,
    )

    assert warnings == [{"event": "list_conversations_failed", "err": "forbidden"}]


@pytest.mark.asyncio
async def test_load_conversation_list_projection_builds_peer_username_map() -> None:
    warnings: list[dict[str, object]] = []

    async def _list_conversations(self) -> object:
        return type("_Response", (), {"conversations": []})()

    async def _get_conversations() -> list[dict[str, Any]]:
        return [
            {
                "id": "conv-1",
                "peer_id": "bob-id",
                "peer_username": "bob",
                "last_message_at": 123,
                "unread_count": 2,
            }
        ]

    projection = await load_conversation_list_projection(
        runtime=ClientRuntime(
            client=cast(Any, type("_Client", (), {"list_conversations": _list_conversations})())
        ),
        log_warning=lambda **kwargs: warnings.append(kwargs),
        upsert_conversation_fn=_unexpected_upsert,
        get_conversations_fn=_get_conversations,
    )

    assert warnings == []
    assert projection.conversations == [
        {
            "id": "conv-1",
            "peer_id": "bob-id",
            "peer_username": "bob",
            "last_message_at": 123,
            "unread_count": 2,
        }
    ]
    assert projection.peer_usernames == {"bob-id": "bob"}


@pytest.mark.asyncio
async def test_sync_conversations_from_server_logs_network_failure() -> None:
    class _Client:
        async def list_conversations(self) -> object:
            raise httpx.ConnectError("offline")

    warnings: list[dict[str, object]] = []

    await sync_conversations_from_server(
        runtime=ClientRuntime(client=cast(Any, _Client())),
        log_warning=lambda **kwargs: warnings.append(kwargs),
        upsert_conversation_fn=_unexpected_upsert,
    )

    assert warnings
    assert warnings[0]["event"] == "list_conversations_network_error"


async def _async_value(value: object) -> object:
    return value


async def _unexpected_upsert(**_kwargs: object) -> None:
    msg = "upsert_conversation should not be called"
    raise AssertionError(msg)
