# Current Design Focus

## Active Track 1: Client Orchestration Extraction

We want the client to support more than one UI.
That means the next refactor target is not a Web-specific core.
The next refactor target is a shared client orchestration layer.

Current direction:

- keep `client/api`, `client/crypto`, and `client/state` as infrastructure layers
- extract orchestration out of `client/ui/app.py`
- make Textual UI a thin adapter over shared application flow
- prepare for a future second UI without duplicating login/chat/conversation logic

Recommended first implementation scope:

- extract orchestration first
- do not add Web UI yet
- keep behavior stable
- treat Web UI as a later adapter over the same application layer

Related issues:

- none yet

Planned tickets:

- client orchestration extraction: move `client/ui/app.py` business flow into a shared application layer
- Web UI MVP planning: define login, conversation list, and chat scope after orchestration extraction lands

Related design follow-up:

- [Server + Infra Upgrade Design](/Users/mythic3014/Documents/project/Secure-Instant-Messenger/docs/plans/2026-04-09-server-infra-upgrade-design.md)
- [Reverse Proxy Topology Examples](/Users/mythic3014/Documents/project/Secure-Instant-Messenger/docs/plans/2026-04-09-reverse-proxy-topology-examples.md)

## Active Track 2: Future Self-Hosted Web UI / Reverse Proxy

If the project adds a browser UI, the backend should sit behind a reverse proxy.

Current direction:

- reverse proxy in front of FastAPI
- proxy-managed TLS
- static Web UI served by the proxy
- backend remains the API and WebSocket contract owner

This is intentionally a separate design track from the client orchestration refactor.
Do not mix them into one implementation branch unless there is a strong reason.

Related issues:

- none yet

Planned tickets:

- reverse proxy deployment baseline: add Caddy topology and deployment artifacts
- Nginx parity documentation: provide equivalent reverse-proxy examples after Caddy baseline is settled
- proxy-aware backend review: confirm forwarded-header, origin, and WebSocket assumptions before public self-host deployment

Related design follow-up:

- [Server + Infra Upgrade Design](/Users/mythic3014/Documents/project/Secure-Instant-Messenger/docs/plans/2026-04-09-server-infra-upgrade-design.md)
- [Reverse Proxy Topology Examples](/Users/mythic3014/Documents/project/Secure-Instant-Messenger/docs/plans/2026-04-09-reverse-proxy-topology-examples.md)

## Active Track 3: Existing Security / Hardening Backlog

These items already exist as GitHub issues.
They are active follow-up work, but they are not the same implementation track as client orchestration extraction or reverse-proxy rollout.

Current direction:

- keep these items visible in the design plan instead of letting them drift into a generic issue list
- treat them as adjacent hardening and trust-boundary work
- promote them into execution tracks separately when work starts

Related issues:

- `#32` enhancement(auth): refine coarse IP login throttle behavior `(related server/auth backlog)`
- `#45` design(client/security): define peer bundle revocation and invalidation model `(client security design)`
- `#46` enhancement(client/security): add rejected peer-bundle refresh telemetry and operator visibility `(client security observability)`
- `#47` chore(client/security): strengthen trust-boundary invariant tooling beyond grep-level checks `(client hardening tooling)`

Planned tickets:

- none beyond the existing GitHub issues above

## Issue Linkage Rules

- active plan items should link to a GitHub issue when execution starts
- design-only items may remain `Planned` until promoted
- once an issue exists, replace the placeholder with the real issue number in both `docs/plan.md` and `docs/TASKS.md`
- GitHub issue is the execution tracker; `docs/plan.md` is the design and decision tracker

## Decision Snapshot

- first refactor the client orchestration layer
- do not start with a Web-specific core
- treat Web UI as a second adapter, not a replacement for the Textual client
- keep server business refactor out of this phase
- treat reverse proxy / self-host deployment as a separate infrastructure track
- keep existing security and hardening issues visible, but do not mix them into unrelated implementation tracks
