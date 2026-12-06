"""Тесты фонового мониторинга статусов подключений и событий WebSocket (P1.8)."""

import asyncio
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.ws import ws_manager
from app.core.config import get_settings
from app.db.init_db import init_db
from app.main import app
from app.services.connections import create_connection
from app.services.monitor import (
    StatusMonitor,
    check_all_connections,
    get_latest_statuses,
    get_status_history,
)


def _setup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "monitor.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    init_db()
    return db_path


def test_monitor_checks_connections_and_writes_server_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_env(tmp_path, monkeypatch)
    try:
        target_sqlite = tmp_path / "target.db"
        up_conn = create_connection(
            name="sqlite-ok",
            kind="sqlite",
            params={"file_path": str(target_sqlite)},
            db_path=db_path,
        )
        down_conn = create_connection(
            name="sqlite-missing-ro",
            kind="sqlite",
            params={"file_path": str(tmp_path / "absent.db")},
            read_only=True,
            db_path=db_path,
        )

        results = asyncio.run(check_all_connections(broadcaster=None, db_path=db_path))
        assert len(results) == 2

        latest = get_latest_statuses(db_path=db_path)
        assert latest[up_conn.id]["status"] == "up"
        assert latest[down_conn.id]["status"] == "down"
        assert latest[down_conn.id]["error"]

        history = get_status_history(up_conn.id, db_path=db_path)
        assert len(history) == 1
    finally:
        get_settings.cache_clear()


def test_monitor_broadcasts_server_status_to_websocket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_env(tmp_path, monkeypatch)
    try:
        target_sqlite = tmp_path / "ws_target.db"
        conn = create_connection(
            name="ws-sqlite",
            kind="sqlite",
            params={"file_path": str(target_sqlite)},
            db_path=db_path,
        )

        with TestClient(app) as client:
            with client.websocket_connect("/ws/events") as ws:
                hello = ws.receive_json()
                assert hello == {"type": "connected", "status": "ok"}

                asyncio.run(check_all_connections(broadcaster=ws_manager, db_path=db_path))
                event = ws.receive_json()
                assert event["type"] == "server_status"
                assert event["data"]["connection_id"] == conn.id
                assert event["data"]["status"] == "up"
    finally:
        get_settings.cache_clear()


def test_status_monitor_start_and_stop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = _setup_env(tmp_path, monkeypatch)
    try:
        create_connection(
            name="loop-sqlite",
            kind="sqlite",
            params={"file_path": str(tmp_path / "loop.db")},
            db_path=db_path,
        )

        async def _run() -> None:
            mon = StatusMonitor(interval_seconds=60, broadcaster=None, db_path=db_path)
            mon.start()
            await asyncio.sleep(0.15)
            await mon.stop()

        asyncio.run(_run())
        latest = get_latest_statuses(db_path=db_path)
        assert len(latest) == 1
    finally:
        get_settings.cache_clear()
