from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import parse_qs

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from client.application.auth import (
    AuthenticatedSession,
    build_default_login_context,
    login_into_runtime,
    rehydrate_outbound_counters,
)
from client.application.chat import load_chat_history_state, process_outgoing_message
from client.application.chat import send_message_state as orchestrate_send_message_state
from client.application.conversation import (
    ConversationListProjection,
    ConversationSelection,
    OpenConversationTransition,
    load_conversation_list_projection,
    open_conversation_transition,
)
from client.application.runtime import ClientRuntime
from client.crypto.storage import save_sessions
from client.state.store import get_conversations, get_messages, reset_unread, upsert_conversation
from client.ui.contracts import ChatHistoryResult, UIBanner, UIScreenState
from client.use_cases.login import LoginContext, LoginFailed
from client.use_cases.results import Success
from client.use_cases.send_message import ensure_session

router = APIRouter(prefix="/web", tags=["web"])
SESSION_COOKIE_NAME = "im_web_session"


LoginIntoRuntimeCallable = Callable[..., Awaitable[LoginFailed | AuthenticatedSession]]
LoadConversationListProjectionCallable = Callable[..., Awaitable[ConversationListProjection]]
OpenConversationTransitionCallable = Callable[..., Awaitable[OpenConversationTransition]]
LoadChatHistoryStateCallable = Callable[..., Awaitable[ChatHistoryResult]]
SendMessageStateCallable = Callable[..., Awaitable[Any]]
ScreenKind = Literal["ok", "empty", "loading", "degraded", "blocked", "error"]


@dataclass
class WebAdapter:
    runtime: ClientRuntime
    server_url: str
    verify_tls: bool
    ca_cert: str | None
    pin_sha256: str | None
    password: str | None = None
    user_id: str | None = None
    peer_usernames: dict[str, str] | None = None
    login_into_runtime_fn: LoginIntoRuntimeCallable = login_into_runtime
    login_context_factory: Callable[[], LoginContext] | None = None
    rehydrate_outbound_counters_fn: Callable[[dict[str, Any]], dict[str, int]] = (
        rehydrate_outbound_counters
    )
    load_conversation_list_projection_fn: LoadConversationListProjectionCallable = (
        load_conversation_list_projection
    )
    open_conversation_transition_fn: OpenConversationTransitionCallable = (
        open_conversation_transition
    )
    load_chat_history_state_fn: LoadChatHistoryStateCallable = load_chat_history_state
    send_message_state_fn: SendMessageStateCallable | None = None
    ttl_settings: dict[str, int | None] | None = None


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
        peer_usernames={},
    )
    adapter.login_context_factory = lambda: build_default_login_context(
        server_url=adapter.server_url,
        verify_tls=adapter.verify_tls,
        ca_cert=adapter.ca_cert,
        pin_sha256=adapter.pin_sha256,
    )
    adapter.send_message_state_fn = lambda **kwargs: _default_send_message_state(
        adapter,
        **kwargs,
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
    singleton_adapter = getattr(request.app.state, "web_adapter", None)
    if isinstance(singleton_adapter, WebAdapter):
        return singleton_adapter

    session_store = getattr(request.app.state, "web_adapter_sessions", None)
    if session_store is None:
        raise RuntimeError("Web adapter is not configured")
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if session_id is None:
        raise RuntimeError("Web adapter session is not configured")
    adapter = session_store.get(session_id)
    if not isinstance(adapter, WebAdapter):
        raise RuntimeError("Web adapter session is not configured")
    return adapter


def _session_bound_web_adapter(request: Request) -> tuple[WebAdapter | None, str | None]:
    singleton_adapter = getattr(request.app.state, "web_adapter", None)
    if isinstance(singleton_adapter, WebAdapter):
        return singleton_adapter, None

    session_store = getattr(request.app.state, "web_adapter_sessions", None)
    if session_store is None:
        raise RuntimeError("Web adapter is not configured")
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if session_id is None:
        return None, None
    adapter = session_store.get(session_id)
    if not isinstance(adapter, WebAdapter):
        return None, None
    return adapter, session_id


def _render_conversations_page(*, username: str, conversations: list[dict[str, Any]]) -> str:
    items = "".join(
        (f"<li>{conversation['peer_username']} (unread={conversation['unread_count']})</li>")
        for conversation in conversations
    )
    return f"<html><body><h1>Conversations for {username}</h1><ul>{items}</ul></body></html>"


def _local_history_unavailable_banner() -> UIBanner:
    return UIBanner(
        code="local_history_unavailable",
        severity="warning",
        title="history",
        message="Local history unavailable",
    )


def _build_screen_state(
    kind: ScreenKind,
    *banners: UIBanner,
    disabled_actions: tuple[str, ...] = (),
) -> UIScreenState:
    return UIScreenState(
        kind=kind,
        banners=banners,
        primary_banner=banners[0] if banners else None,
        disabled_actions=disabled_actions,
    )


def _render_chat_page(
    *,
    peer_username: str,
    messages: tuple[dict[str, Any], ...] | list[dict[str, Any]],
    error: str | None = None,
) -> str:
    error_html = f"<p>{error}</p>" if error else ""
    items = "".join(f"<li>{message['body']}</li>" for message in messages)
    return (
        "<html><body>"
        f"<h1>Conversation with {peer_username}</h1>"
        f"{error_html}"
        f"<ul>{items}</ul>"
        '<form method="post" action="">'
        '<input name="text" />'
        '<button type="submit">Send</button>'
        "</form>"
        "</body></html>"
    )


def _persist_sessions(adapter: WebAdapter) -> None:
    if adapter.runtime.local_keys and adapter.password and adapter.runtime.username:
        save_sessions(adapter.runtime.username, adapter.password, adapter.runtime.sessions)


def _network_unavailable_banner() -> UIBanner:
    return UIBanner(
        code="network_unavailable",
        severity="warning",
        title="offline",
        message="The server is unreachable. Retry when the connection recovers.",
    )


def _server_error_banner(message: str) -> UIBanner:
    return UIBanner(
        code="server_error",
        severity="error",
        title="server",
        message=message,
    )


def _local_security_banner(message: str) -> UIBanner:
    return UIBanner(
        code="message_send_blocked",
        severity="error",
        title="blocked",
        message=message,
        persistent=True,
        dismissible=False,
    )


def _map_exception_to_banner(exc: Exception) -> UIBanner:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, str):
        return _server_error_banner(detail)
    return UIBanner(
        code="message_send_failed",
        severity="error",
        title="Send failed",
        message="The message could not be sent.",
    )


async def _default_send_message_state(adapter: WebAdapter, **kwargs: Any) -> Any:
    ttl_settings = adapter.ttl_settings
    if ttl_settings is None:
        ttl_settings = {}
        adapter.ttl_settings = ttl_settings
    return await orchestrate_send_message_state(
        runtime=adapter.runtime,
        user_id=adapter.user_id,
        peer_usernames=adapter.peer_usernames or {},
        ttl_settings=ttl_settings,
        persist_sessions=lambda: _persist_sessions(adapter),
        conversation_id=kwargs["conversation_id"],
        peer_id=kwargs["peer_id"],
        plaintext=kwargs["plaintext"],
        ensure_session_fn=ensure_session,
        build_screen_state=_build_screen_state,
        local_security_banner=_local_security_banner,
        server_error_banner=_server_error_banner,
        network_unavailable_banner=_network_unavailable_banner(),
        log_warning=lambda **_log_kwargs: None,
    )


@router.get("/login", response_class=HTMLResponse)
async def login_page() -> HTMLResponse:
    return HTMLResponse(_render_login_page())


@router.post("/login")
async def login_submit(request: Request) -> Response:
    adapter, session_id = _session_bound_web_adapter(request)
    if adapter is None:
        session_store = getattr(request.app.state, "web_adapter_sessions", None)
        if session_store is None:
            raise RuntimeError("Web adapter session store is not configured")
        session_id, created_adapter = session_store.create()
        if not isinstance(created_adapter, WebAdapter):
            raise RuntimeError("Web adapter factory returned an invalid adapter")
        adapter = created_adapter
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
    response = RedirectResponse(url="/web/conversations", status_code=303)
    if session_id is not None:
        response.set_cookie(
            SESSION_COOKIE_NAME,
            session_id,
            httponly=True,
            samesite="lax",
        )
    return response


@router.get("/conversations", response_class=HTMLResponse)
async def conversations_page(request: Request) -> Response:
    adapter, _session_id = _session_bound_web_adapter(request)
    if adapter is None or not adapter.runtime.username or adapter.runtime.client is None:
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


@router.get("/conversations/{conversation_id}", response_class=HTMLResponse)
async def open_conversation_page(
    request: Request,
    conversation_id: str,
    peer_id: str | None = None,
    peer_username: str | None = None,
) -> Response:
    adapter, _session_id = _session_bound_web_adapter(request)
    if adapter is None or not adapter.runtime.username or adapter.runtime.client is None:
        return RedirectResponse(url="/web/login", status_code=303)
    if not peer_id or not peer_username:
        return HTMLResponse(
            "<html><body><h1>Conversation unavailable</h1></body></html>",
            status_code=400,
        )

    peer_usernames = adapter.peer_usernames
    if peer_usernames is None:
        peer_usernames = {}
        adapter.peer_usernames = peer_usernames

    transition = await adapter.open_conversation_transition_fn(
        runtime=adapter.runtime,
        user_id=adapter.user_id,
        peer_usernames=peer_usernames,
        selection=ConversationSelection(
            conversation_id=conversation_id,
            peer_id=peer_id,
            peer_username=peer_username,
        ),
        reset_unread_fn=reset_unread,
    )
    if transition.result != Success():
        return HTMLResponse(
            "<html><body><h1>Conversation unavailable</h1></body></html>",
            status_code=409,
        )

    history = await adapter.load_chat_history_state_fn(
        conversation_id=conversation_id,
        build_screen_state=_build_screen_state,
        local_history_unavailable_banner=_local_history_unavailable_banner(),
        log_warning=lambda **_kwargs: None,
        get_messages_fn=get_messages,
    )
    return HTMLResponse(
        _render_chat_page(
            peer_username=transition.route.peer_username,
            messages=history.messages,
        )
    )


@router.post("/conversations/{conversation_id}/messages")
async def send_message_page(
    request: Request,
    conversation_id: str,
) -> Response:
    adapter, _session_id = _session_bound_web_adapter(request)
    if adapter is None or not adapter.runtime.username or adapter.runtime.client is None:
        return RedirectResponse(url="/web/login", status_code=303)

    form_data = parse_qs((await request.body()).decode("utf-8"), keep_blank_values=True)
    peer_id = form_data.get("peer_id", [""])[0].strip()
    peer_username = form_data.get("peer_username", [""])[0].strip()
    text = form_data.get("text", [""])[0]
    if not peer_id or not peer_username:
        return HTMLResponse(
            "<html><body><h1>Conversation unavailable</h1></body></html>",
            status_code=400,
        )

    send_message_state_fn = adapter.send_message_state_fn
    if send_message_state_fn is None:
        raise RuntimeError("Web adapter send-message state function is not configured")

    projection = await process_outgoing_message(
        conversation_id=conversation_id,
        peer_id=peer_id,
        plaintext=text,
        current_user_id=adapter.user_id or adapter.runtime.username,
        ttl_seconds=(adapter.ttl_settings or {}).get(conversation_id),
        send_message_state_fn=send_message_state_fn,
        build_screen_state=_build_screen_state,
        map_exception_to_banner_fn=_map_exception_to_banner,
    )
    if projection.append_to_chat:
        return RedirectResponse(
            url=(
                f"/web/conversations/{conversation_id}"
                f"?peer_id={peer_id}&peer_username={peer_username}"
            ),
            status_code=303,
        )

    error = None
    primary_banner = projection.result.state.primary_banner
    if primary_banner is not None:
        error = primary_banner.message
    return HTMLResponse(
        _render_chat_page(peer_username=peer_username, messages=(), error=error),
        status_code=400,
    )
