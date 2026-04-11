from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from client.application.auth import (
    AuthenticatedSession,
    build_default_login_context,
    login_into_runtime,
    rehydrate_outbound_counters,
)
from client.application.conversation import (
    ConversationListProjection,
    load_conversation_list_projection,
)
from client.application.runtime import ClientRuntime
from client.state.store import get_conversations, upsert_conversation
from client.use_cases.login import LoginContext, LoginFailed

router = APIRouter(prefix="/web", tags=["web"])


LoginIntoRuntimeCallable = Callable[..., Awaitable[LoginFailed | AuthenticatedSession]]
LoadConversationListProjectionCallable = Callable[..., Awaitable[ConversationListProjection]]


@dataclass
class WebAdapter:
    runtime: ClientRuntime
    server_url: str
    verify_tls: bool
    ca_cert: str | None
    pin_sha256: str | None
    password: str | None = None
    user_id: str | None = None
    login_into_runtime_fn: LoginIntoRuntimeCallable = login_into_runtime
    login_context_factory: Callable[[], LoginContext] | None = None
    rehydrate_outbound_counters_fn: Callable[[dict[str, Any]], dict[str, int]] = (
        rehydrate_outbound_counters
    )
    load_conversation_list_projection_fn: LoadConversationListProjectionCallable = (
        load_conversation_list_projection
    )


def build_default_web_adapter(
    *,
    server_url: str = "https://localhost:8443",
    verify_tls: bool = True,
    ca_cert: str | None = None,
    pin_sha256: str | None = None,
) -> WebAdapter:
    adapter = WebAdapter(
        runtime=ClientRuntime(),
        server_url=server_url,
        verify_tls=verify_tls,
        ca_cert=ca_cert,
        pin_sha256=pin_sha256,
    )
    adapter.login_context_factory = lambda: build_default_login_context(
        server_url=adapter.server_url,
        verify_tls=adapter.verify_tls,
        ca_cert=adapter.ca_cert,
        pin_sha256=adapter.pin_sha256,
    )
    return adapter


def _render_login_page(*, error: str | None = None, username: str = "") -> str:
    error_html = f"<p>{error}</p>" if error else ""
    return (
        "<html><body>"
        "<h1>Login</h1>"
        f"{error_html}"
        '<form method="post" action="/web/login">'
        f'<input name="username" value="{username}" />'
        '<input name="password" type="password" />'
        '<input name="totp_code" />'
        '<button type="submit">Sign in</button>'
        "</form>"
        "</body></html>"
    )


def _web_adapter(request: Request) -> WebAdapter:
    adapter = getattr(request.app.state, "web_adapter", None)
    if not isinstance(adapter, WebAdapter):
        raise RuntimeError("Web adapter is not configured")
    return adapter


def _render_conversations_page(*, username: str, conversations: list[dict[str, Any]]) -> str:
    items = "".join(
        (f"<li>{conversation['peer_username']} (unread={conversation['unread_count']})</li>")
        for conversation in conversations
    )
    return f"<html><body><h1>Conversations for {username}</h1><ul>{items}</ul></body></html>"


@router.get("/login", response_class=HTMLResponse)
async def login_page() -> HTMLResponse:
    return HTMLResponse(_render_login_page())


@router.post("/login")
async def login_submit(request: Request) -> Response:
    adapter = _web_adapter(request)
    form_data = parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True)
    username = form_data.get("username", [""])[0].strip()
    password = form_data.get("password", [""])[0]
    totp_code = form_data.get("totp_code", [""])[0].strip()
    login_context_factory = adapter.login_context_factory
    if login_context_factory is None:
        raise RuntimeError("Web adapter login context factory is not configured")

    result = await adapter.login_into_runtime_fn(
        runtime=adapter.runtime,
        context=login_context_factory(),
        username=username,
        password=password,
        totp_code=totp_code,
        rehydrate_outbound_counters=adapter.rehydrate_outbound_counters_fn,
    )
    if isinstance(result, LoginFailed):
        return HTMLResponse(
            _render_login_page(error=result.message, username=username),
            status_code=401,
        )

    adapter.password = result.password
    adapter.user_id = result.user_id
    return RedirectResponse(url="/web/conversations", status_code=303)


@router.get("/conversations", response_class=HTMLResponse)
async def conversations_page(request: Request) -> Response:
    adapter = _web_adapter(request)
    if not adapter.runtime.username or adapter.runtime.client is None:
        return RedirectResponse(url="/web/login", status_code=303)

    projection = await adapter.load_conversation_list_projection_fn(
        runtime=adapter.runtime,
        log_warning=lambda **_kwargs: None,
        upsert_conversation_fn=upsert_conversation,
        get_conversations_fn=get_conversations,
    )
    return HTMLResponse(
        _render_conversations_page(
            username=adapter.runtime.username,
            conversations=projection.conversations,
        )
    )
