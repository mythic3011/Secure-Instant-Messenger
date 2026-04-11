# Web UI MVP Adapter Implementation Plan

Goal: add a narrow Web UI MVP adapter for login, conversation list, open conversation, chat history display, and send message without duplicating client orchestration logic.

## Scope Guardrails

- do not redesign backend API contracts
- do not mix reverse proxy deployment into this slice
- do not include registration, friends, settings, browser push, or service workers
- do not reintroduce a large `client.application` barrel

## MVP Contract

The first browser slice should support:

- login
- conversation list
- open conversation
- chat history display
- send message

The first browser slice should not require:

- websocket live updates
- offline browser persistence
- trust-management UI
- friend request workflows

## Recommended Approach

Use a server-rendered Web adapter first.

Why:

- narrowest path to a second UI
- easiest way to reuse `client/application/auth.py`, `conversation.py`, and `chat.py`
- avoids forcing a frontend build stack into the same branch
- keeps browser MVP focused on adapter work, not platform ambition

## Proposed File Layout

New files:

- `client/web/__init__.py`
- `client/web/app.py`
- `client/web/routes.py`
- `client/web/templates/base.html`
- `client/web/templates/login.html`
- `client/web/templates/conversations.html`
- `client/web/templates/chat.html`
- `tests/unit/test_web_routes.py`

Likely modified files:

- `pyproject.toml`
- `README.md`
- `docs/ARCHITECTURE.md`
- `docs/TASKS.md`

## Execution Plan

### Task 1: Web adapter entrypoint

- add a minimal `client/web/app.py` FastAPI adapter entry
- add route-level tests for `GET /web/login` and `GET /web/conversations`
- keep this slice to route existence and app construction only

### Task 2: Login adapter flow

- render a thin login HTML form first
- prepare a minimal Web login adapter without introducing browser session/state infrastructure yet
- call `client.application.auth.login_into_runtime`
- handle success and `LoginFailed` without duplicating auth orchestration

### Task 3: Conversation list page

- add authenticated `GET /web/conversations`
- call `client.application.conversation.load_conversation_list_projection`
- render conversation rows from the projection

### Task 4: Open conversation + chat history page

- add `GET /web/conversations/{conversation_id}`
- call `open_conversation_transition`
- call `load_chat_history_state`
- render selected conversation plus history

### Task 5: Send-message POST flow

- add `POST /web/conversations/{conversation_id}/messages`
- call `client.application.chat.process_outgoing_message`
- map success, expected failure, and blocked projections into Web UI state
- keep unexpected exceptions as log-and-propagate failures

### Task 6: Docs update

- record `client/web/*` as a second adapter over `client/application/*`
- keep wording explicit that this is MVP browser scope, not full parity

## Verification Plan

- `uv run ruff check client/web tests/unit/test_web_routes.py`
- `uv run --extra dev pytest tests/unit/test_web_routes.py -q`
- `uv run --extra dev pytest tests/unit/test_application_auth.py tests/unit/test_application_chat.py tests/unit/test_application_conversation.py tests/unit/test_ui_security.py -q`

## Main Risks

- forcing browser state into `ClientRuntime` too early
- mixing websocket live updates into the first synchronous page-flow slice
- letting browser-specific needs leak back into the Textual adapter

## Decision Snapshot

- the next implementation slice should be a Web UI MVP adapter
- the Web UI should consume the shared application layer, not replace it
- first slice should stay at login + conversation list + chat send

## Current Implementation Status

- Task 1 is implemented: `client/web/app.py` and `client/web/routes.py` now expose the browser adapter entrypoint and initial route surface
- Task 2 is implemented for MVP scope: `/web/login` now has a basic POST flow that reuses `client.application.auth.login_into_runtime`
- Task 3 is implemented for MVP scope: `/web/conversations` now requires authenticated runtime state and renders the shared conversation-list projection
- Task 4 is implemented for MVP scope: `GET /web/conversations/{conversation_id}` now reuses shared open-conversation and chat-history read logic
- Task 5 is implemented for MVP scope: `POST /web/conversations/{conversation_id}/messages` now reuses shared send-message orchestration
- the current browser path now uses a minimal cookie-bound in-memory session per browser client
- the current browser path still intentionally does not provide durable browser session persistence, a production auth/session model, template rendering, websocket updates, trust-management UI, or friend workflows
