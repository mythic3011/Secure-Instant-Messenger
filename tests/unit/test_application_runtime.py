from __future__ import annotations

from typing import Any, cast

from client.application.runtime import ClientRuntime


def test_client_runtime_defaults_are_empty() -> None:
    runtime = ClientRuntime()

    assert runtime.username == ""
    assert runtime.client is None
    assert runtime.local_keys is None
    assert runtime.sessions == {}
    assert runtime.counters == {}


def test_client_runtime_reset_for_logout_clears_state() -> None:
    runtime = ClientRuntime(
        username="alice",
        client=cast(Any, object()),
        local_keys=cast(Any, object()),
        sessions={"conv-1": cast(Any, object())},
        counters={"conv-1": 3},
    )

    runtime.reset_for_logout()

    assert runtime.username == ""
    assert runtime.client is None
    assert runtime.local_keys is None
    assert runtime.sessions == {}
    assert runtime.counters == {}

    runtime.sessions["conv-2"] = cast(Any, object())
    runtime.counters["conv-2"] = 1

    assert list(runtime.sessions) == ["conv-2"]
    assert runtime.counters["conv-2"] == 1
