# Web UI MVP Application Adapter Note

Date: 2026-04-11

## Summary

The client orchestration extraction is now complete enough to support a second
UI adapter.

This does not mean the project already has a browser-ready client core.
It means the business-flow seam now exists in `client/application/*`, and a Web
UI MVP can be designed as a second adapter over that layer instead of
re-implementing client flow directly inside browser handlers.

## Recommended MVP Scope

The first Web UI slice should stay narrow:

- login
- conversation list
- open conversation
- chat history display
- send message

Do not include in the first Web UI MVP:

- registration
- friends management
- settings / trust management UI
- rich reconnect state
- offline-first browser persistence
- browser push / service worker work

## Shared Layer Reuse

The Web UI MVP should reuse these existing feature modules first:

- `client.application.auth`
- `client.application.conversation`
- `client.application.chat`

These modules already encapsulate the main orchestration for:

- login/logout runtime hydration
- conversation list loading and open-conversation transition
- chat history projection and outgoing-message flow

`client.application.websocket` should be treated as second-phase browser work,
not mandatory for the first page-load MVP.

## Adapter Boundary

The browser adapter should own:

- request/response handling for HTTP endpoints or server-rendered actions
- browser-specific session storage decisions
- page/view rendering
- form binding and client-side interaction details

The shared application layer should continue to own:

- flow control
- projection logic
- expected-error handling for client workflows
- coordination across transport, crypto, local state, and use-case helpers

## Important Constraint

The current `client/application/*` modules still assume Python runtime objects,
including `ClientRuntime`, local secure storage helpers, and current client API
contracts.

So the Web UI MVP should not start by trying to import the Textual adapter or
pretend the browser is the same runtime.

Instead, it should introduce a Web-specific adapter that consumes the same
feature modules where that is already natural, and only extract additional
cross-UI seams when the browser path proves a real mismatch.

## Recommended First Design Ticket

If work starts, the first implementation ticket should be phrased narrowly:

- define a Web UI MVP adapter for login, conversation list, and send-message flow
- reuse `client/application/auth.py`, `conversation.py`, and `chat.py` where possible
- do not redesign server contracts in the same branch
- do not mix reverse-proxy deployment work into the same implementation slice

## Decision Snapshot

- the next meaningful design step is a Web UI MVP adapter plan
- the Web UI should be a second adapter over the application layer
- the first browser slice should focus on login + conversation list + chat send
- reverse proxy, browser deployment, and broader infra remain a separate track
