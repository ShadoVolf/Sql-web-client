"""Проверка WebSocket-эндпоинта /ws/events."""

from fastapi.testclient import TestClient

from app.main import app


def test_ws_events_connects_and_sends_initial_message() -> None:
    client = TestClient(app)
    with client.websocket_connect("/ws/events") as ws:
        msg = ws.receive_json()
        assert msg == {"type": "connected", "status": "ok"}
