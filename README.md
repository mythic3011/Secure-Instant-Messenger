# Secure Instant Messenger

A Python messaging project with a Textual terminal client and a FastAPI server. Conversations use end to end encryption, with checks for duplicate messages and changes to peer keys.

## See it in action

<img src="docs/media/chat.png" alt="Chat with sample messages" width="48%"> <img src="docs/media/friends.png" alt="Incoming sample friend requests" width="48%">

The recordings use local sample accounts and a disposable database.

- [Message exchange video](docs/media/exchange.mp4) · [English captions](docs/media/exchange.vtt)
- [Replay protection video](docs/media/replay.mp4) · [English captions](docs/media/replay.vtt)

## Quick start

You need Python 3.12 or later, `uv`, and Docker Compose. Run these commands from the repository root.

```sh
sh ./install.sh --fix
docker compose up --build
```

In a second terminal, start the client.

```sh
sh scripts/launch/run-client.sh https://localhost:8443 --ca-cert ./certs/server.crt
```

For Windows setup, direct server debugging and common errors, see the [setup guide](docs/GETTING_STARTED.md).

## Navigate the project

| Guide | Contents |
| --- | --- |
| [Setup and testing](docs/GETTING_STARTED.md) | Installation, test commands, workflow and troubleshooting |
| [Architecture and protocol](docs/ARCHITECTURE.md) | Session design, trust model, replay checks and storage |
| [Deployment](docs/DEPLOY.md) | Platform setup and deployment details |
| [Launch scripts](scripts/README.md) | Public entry points and helper scripts |
| [Bug report](docs/BUG_REPORT.md) | Recorded issues and investigation notes |

The client is in `client/`, the server in `server/`, and shared message models in `shared/`. Tests are in `tests/`.

## Scope

This is a learning project and is not intended for production use.
