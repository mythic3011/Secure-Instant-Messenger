# Client Application Layer Note

Date: 2026-04-11

## Summary

The client orchestration extraction is complete.
`client/ui/app.py` is no longer the main owner of login, conversation, chat,
friends, registration, and incoming-message business flow.

Those flows now live in feature-scoped application modules:

- `client/application/auth.py`
- `client/application/chat.py`
- `client/application/conversation.py`
- `client/application/friends.py`
- `client/application/register.py`
- `client/application/websocket.py`

## Responsibility Boundary

`client/ui/app.py` is now responsible for:

- Textual event wiring
- screen transitions and widget updates
- adapter-level state handoff into application functions

`client/application/*.py` is now responsible for:

- client-side orchestration and flow control
- projection building for the UI
- expected-error handling for application workflows
- coordination across `client/api`, `client/crypto`, `client/state`, and use-case helpers

Infrastructure ownership stays unchanged:

- `client/api/*` for transport
- `client/crypto/*` for cryptographic primitives and secure local storage
- `client/state/*` for local SQLite persistence

## Naming Outcome

The temporary `*_orchestrator.py` layer has been removed.
Feature modules are now the only implementation owners.

The `client.application` package root is intentionally minimal and should not
grow back into a large public barrel. New imports should prefer feature modules
directly, for example:

- `client.application.auth`
- `client.application.chat`
- `client.application.websocket`

## Why This Matters

This keeps the Textual client as one adapter rather than the core of the
system. It also creates a stable application-layer seam for a future second UI,
such as a self-hosted Web UI, without duplicating business flow or re-embedding
security-sensitive orchestration in another presentation layer.
