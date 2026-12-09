"""WebSocket-эндпоинт /ws/events и менеджер рассылки событий клиентам (P0.5, P1.8)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.core.auth import decode_access_token
from app.core.config import get_settings
from app.core.errors import AppError

logger = logging.getLogger(__name__)
router = APIRouter(tags=["ws"])


class WebSocketManager:
    """Хранит активные WebSocket-соединения и рассылает события всем клиентам."""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, websocket: WebSocket) -> None:
        await websocket.accept()
        async with self._lock:
            self._clients.add(websocket)

    async def disconnect(self, websocket: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(websocket)

    async def broadcast(self, event: dict[str, Any]) -> None:
        async with self._lock:
            clients = list(self._clients)
        dead: list[WebSocket] = []
        for client in clients:
            try:
                await client.send_json(event)
            except Exception:
                dead.append(client)
        if dead:
            async with self._lock:
                for client in dead:
                    self._clients.discard(client)

    @property
    def client_count(self) -> int:
        return len(self._clients)


ws_manager = WebSocketManager()


@router.websocket("/ws/events")
async def events_ws(websocket: WebSocket) -> None:
    """Поддерживает постоянное соединение для уведомлений о статусах и заданиях.

    При включенной авторизации (P8.1) соединение принимает access-токен в
    параметре ?token=...; без корректного токена соединение закрывается.
    """
    if get_settings().auth_required:
        token = (websocket.query_params.get("token") or "").strip()
        try:
            payload = decode_access_token(token)
        except AppError:
            await websocket.close(code=4401)
            return
        websocket.state.user = str(payload.get("sub", "anonymous"))
        websocket.state.role = str(payload.get("role", "viewer"))
    await ws_manager.connect(websocket)
    try:
        await websocket.send_json({"type": "connected", "status": "ok"})
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
    finally:
        await ws_manager.disconnect(websocket)
