"""Тесты публикации и рассылки событий ws_events по WebSocket (P5.9)."""

import asyncio
import sqlite3
from pathlib import Path

import pytest

from app.services.events import (
    fetch_events_after,
    fetch_last_event_id,
    prune_events,
    publish_event,
    ws_events_bridge,
)


def _init_db(db_path: Path) -> None:
    from app.db.init_db import apply_schema

    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / "service.db"
    _init_db(path)
    return path


def test_publish_and_fetch_events(db: Path) -> None:
    assert publish_event({"type": "job_started", "job_id": 1}, db_path=db) is not None
    assert (
        publish_event({"type": "job_finished", "job_id": 1, "status": "ok"}, db_path=db)
        is not None
    )
    last = fetch_last_event_id(db_path=db)
    assert last >= 2

    events, new_last = fetch_events_after(0, db_path=db)
    assert [event["type"] for event in events] == ["job_started", "job_finished"]
    assert new_last == last

    # Повторный запрос от последнего идентификатора ничего не возвращает
    empty, same_last = fetch_events_after(new_last, db_path=db)
    assert empty == []
    assert same_last == new_last


def test_prune_events(db: Path) -> None:
    for i in range(5):
        publish_event({"type": "tick", "i": i}, db_path=db)
    prune_events(keep_rows=2, db_path=db)
    events, _ = fetch_events_after(0, db_path=db)
    assert len(events) == 2
    assert events[-1]["i"] == 4


class _Recorder:
    """Фиктивный рассыльщик: собирает события, отправленные клиентам воркера."""

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def broadcast(self, event: dict) -> None:
        self.sent.append(event)


def test_ws_events_bridge_broadcasts_new_events(db: Path) -> None:
    # Событие до старта моста: не должно рассылаться повторно
    publish_event({"type": "job_started", "job_id": 7}, db_path=db)
    recorder = _Recorder()

    async def scenario() -> list[dict]:
        task = asyncio.create_task(ws_events_bridge(recorder, interval_seconds=0.05, db_path=db))
        await asyncio.sleep(0.2)
        publish_event({"type": "job_finished", "job_id": 7, "status": "ok"}, db_path=db)
        await asyncio.sleep(0.4)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        return recorder.sent

    sent = asyncio.run(scenario())
    types = [event["type"] for event in sent]
    assert "job_finished" in types
    assert "job_started" not in types, "история до старта моста не рассылается"
