from __future__ import annotations

import secrets
from collections.abc import Callable

from fastapi import FastAPI

from client.web.routes import build_default_web_adapter
from client.web.routes import router as web_router


class WebAdapterSessionStore:
    def __init__(self, *, adapter_factory: Callable[[], object]) -> None:
        self._adapter_factory = adapter_factory
        self._sessions: dict[str, object] = {}

    def create(self) -> tuple[str, object]:
        session_id = secrets.token_urlsafe(24)
        adapter = self._adapter_factory()
        self._sessions[session_id] = adapter
        return session_id, adapter

    def get(self, session_id: str) -> object | None:
        return self._sessions.get(session_id)


def create_app(
    *,
    adapter: object | None = None,
    adapter_factory: Callable[[], object] | None = None,
) -> FastAPI:
    app = FastAPI(title="COMP3334 Secure IM Web MVP", version="0.1.0")
    if adapter is not None:
        app.state.web_adapter = adapter
    else:
        factory = adapter_factory or build_default_web_adapter
        app.state.web_adapter_sessions = WebAdapterSessionStore(adapter_factory=factory)
    app.include_router(web_router)
    return app


app = create_app()
