from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import HTMLResponse

router = APIRouter(prefix="/web", tags=["web"])


@router.get("/login", response_class=HTMLResponse)
async def login_page() -> HTMLResponse:
    return HTMLResponse("<html><body><h1>Login</h1></body></html>")


@router.get("/conversations", response_class=HTMLResponse)
async def conversations_page() -> HTMLResponse:
    return HTMLResponse("<html><body><h1>Conversations</h1></body></html>")
