from __future__ import annotations

from fastapi.testclient import TestClient

from client.web.app import create_app


def test_web_app_exposes_login_and_conversation_routes() -> None:
    client = TestClient(create_app())

    login_response = client.get("/web/login")
    conversations_response = client.get("/web/conversations")

    assert login_response.status_code == 200
    assert "Login" in login_response.text

    assert conversations_response.status_code == 200
    assert "Conversations" in conversations_response.text
