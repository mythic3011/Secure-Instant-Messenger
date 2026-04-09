from __future__ import annotations

from dataclasses import dataclass, field

from client.api.client import IMClient
from client.crypto.storage import LocalKeys, SessionState


@dataclass
class ClientRuntime:
    username: str = ""
    client: IMClient | None = None
    local_keys: LocalKeys | None = None
    sessions: dict[str, SessionState] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)

    def reset_for_logout(self) -> None:
        self.username = ""
        self.client = None
        self.local_keys = None
        self.sessions.clear()
        self.counters.clear()
