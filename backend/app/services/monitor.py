"""Фоновый мониторинг доступности подключений и рассылка статусов (P1.8)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from pathlib import Path
from typing import Any

from app.api.ws import WebSocketManager, ws_manager
from app.db.adapters import create_adapter
from app.db.service_db import service_db_session
from app.services.audit import log_error
from app.services.connections import get_connection_config, list_connections
from app.services.metrics import record_access_metric

logger = logging.getLogger(__name__)


def record_server_status(
    connection_id: int,
    status: str,
    latency_ms: int | None = None,
    error: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Записывает результат проверки сервера БД в таблицу server_status."""
    normalized = "up" if status == "up" else "down"
    with service_db_session(db_path) as conn:
        cur = conn.execute(
            "INSERT INTO server_status (connection_id, status, latency_ms, error) "
            "VALUES (?, ?, ?, ?)",
            (connection_id, normalized, latency_ms, error),
        )
        row = conn.execute(
            "SELECT id, connection_id, checked_at, status, latency_ms, error "
            "FROM server_status WHERE id = ?",
            (cur.lastrowid,),
        ).fetchone()
    assert row is not None
    return dict(row)


def get_latest_statuses(db_path: Path | None = None) -> dict[int, dict[str, Any]]:
    """Возвращает последний зафиксированный статус для каждого подключения."""
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            """
            SELECT s.id, s.connection_id, s.checked_at, s.status, s.latency_ms, s.error
            FROM server_status s
            INNER JOIN (
                SELECT connection_id, MAX(id) AS max_id
                FROM server_status
                GROUP BY connection_id
            ) latest ON latest.max_id = s.id
            """
        ).fetchall()
    return {int(row["connection_id"]): dict(row) for row in rows}


def get_status_history(
    connection_id: int,
    limit: int = 50,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Возвращает историю проверок статуса для указанного подключения."""
    safe_limit = max(1, min(limit, 500))
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT id, connection_id, checked_at, status, latency_ms, error "
            "FROM server_status WHERE connection_id = ? "
            "ORDER BY id DESC LIMIT ?",
            (connection_id, safe_limit),
        ).fetchall()
    return [dict(row) for row in rows]


def check_connection_status(
    connection_id: int,
    connection_name: str = "",
    connection_kind: str = "",
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Проверяет одно подключение, пишет server_status и access_metrics."""
    try:
        config = get_connection_config(connection_id, db_path=db_path)
        adapter = create_adapter(config)
        result = adapter.test_connection()
        record_access_metric(connection_id, "ping", result.latency_ms, db_path=db_path)
        saved = record_server_status(
            connection_id=connection_id,
            status="up" if result.ok else "down",
            latency_ms=result.latency_ms,
            error=result.error,
            db_path=db_path,
        )
        saved["server_version"] = result.server_version
        if not result.ok and result.error:
            # Недоступность сервера БД дублируется в журнал ошибок (P7.2)
            log_error(
                user="monitor",
                connection_id=connection_id,
                source="monitor",
                message=result.error,
                error_code="server_down",
                context={"name": connection_name, "kind": connection_kind},
                db_path=db_path,
            )
    except Exception as exc:
        saved = record_server_status(
            connection_id=connection_id,
            status="down",
            latency_ms=None,
            error=str(exc),
            db_path=db_path,
        )
        saved["server_version"] = None
        log_error(
            user="monitor",
            connection_id=connection_id,
            source="monitor",
            message=str(exc) or type(exc).__name__,
            error_code="server_check_failed",
            exc=exc,
            context={"name": connection_name, "kind": connection_kind},
            db_path=db_path,
        )

    if connection_name:
        saved["name"] = connection_name
    if connection_kind:
        saved["kind"] = connection_kind
    return saved


async def check_all_connections(
    broadcaster: WebSocketManager | None = None,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Опрашивает все сохраненные подключения и рассылает события по WebSocket."""
    connections = await asyncio.to_thread(list_connections, db_path)
    results: list[dict[str, Any]] = []
    for item in connections:
        payload = await asyncio.to_thread(
            check_connection_status,
            item.id,
            item.name,
            item.kind,
            db_path,
        )
        results.append(payload)
        if broadcaster is not None:
            await broadcaster.broadcast({"type": "server_status", "data": payload})
    return results


class StatusMonitor:
    """Фоновая задача периодического пинга всех подключений."""

    def __init__(
        self,
        interval_seconds: int = 30,
        broadcaster: WebSocketManager | None = None,
        db_path: Path | None = None,
    ) -> None:
        self.interval_seconds = max(1, interval_seconds)
        self.broadcaster = broadcaster if broadcaster is not None else ws_manager
        self.db_path = db_path
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await check_all_connections(
                    broadcaster=self.broadcaster,
                    db_path=self.db_path,
                )
            except Exception:
                logger.exception("Ошибка фонового мониторинга подключений")
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.interval_seconds,
                )
            except TimeoutError:
                continue

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._stop_event.set()
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self._task
        self._task = None
