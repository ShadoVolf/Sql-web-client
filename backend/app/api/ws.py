"""WebSocket-эндпоинт /ws/events для рассылки событий клиентам (P0.5)."""

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

router = APIRouter(tags=["ws"])


@router.websocket("/ws/events")
async def events_ws(websocket: WebSocket) -> None:
    """Поддерживает постоянное соединение; рассылка событий добавится на Этапах 1-6."""
    await websocket.accept()
    await websocket.send_json({"type": "connected", "status": "ok"})
    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        pass
