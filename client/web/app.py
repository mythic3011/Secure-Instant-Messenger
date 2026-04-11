from __future__ import annotations

from fastapi import FastAPI

from client.web.routes import build_default_web_adapter
from client.web.routes import router as web_router


def create_app(*, adapter: object | None = None) -> FastAPI:
    app = FastAPI(title="COMP3334 Secure IM Web MVP", version="0.1.0")
    app.state.web_adapter = adapter or build_default_web_adapter()
    app.include_router(web_router)
    return app


app = create_app()
