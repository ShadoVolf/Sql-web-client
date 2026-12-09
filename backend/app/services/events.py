"""Таблица событий ws_events: публикация и рассылка уведомлений по WebSocket (P5.9).

События (например, о запуске и завершении заданий) публикуются в служебную
SQLite любым воркером gunicorn, а каждый воркер рассылает их своим
WebSocket-клиентам через мост ws_events_bridge. Так уведомления доходят до
всех клиентов при любом числе воркеров.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Any

from app.db.service_db import service_db_session

logger = logging.getLogger(__name__)

# Сколько последних событий хранить в таблице
EVENTS_KEEP_ROWS = 500


def publish_event(event: dict[str, Any], db_path: Path | None = None) -> int | None:
    """Публикует событие в таблицу ws_events и возвращает его идентификатор."""
    payload = json.dumps(event, ensure_ascii=False)
    try:
        with service_db_session(db_path) as conn:
            cur = conn.execute("INSERT INTO ws_events (payload) VALUES (?)", (payload,))
            return int(cur.lastrowid)
    except Exception:
        logger.warning("Не удалось опубликовать событие %s", event.get("type"), exc_info=True)
        return None


def fetch_events_after(
    last_id: int,
    *,
    limit: int = 100,
    db_path: Path | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Возвращает события с идентификатором больше last_id по порядку."""
    safe_limit = max(1, min(limit, 1000))
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT id, payload FROM ws_events WHERE id > ? ORDER BY id LIMIT ?",
            (last_id, safe_limit),
        ).fetchall()
    events: list[dict[str, Any]] = []
    for row in rows:
        last_id = max(last_id, int(row["id"]))
        try:
            payload = json.loads(row["payload"])
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict):
            events.append(payload)
    return events, last_id


def fetch_last_event_id(db_path: Path | None = None) -> int:
    """Идентификатор последнего события (стартовая точка моста без повторной истории)."""
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT MAX(id) AS max_id FROM ws_events").fetchone()
    return int(row["max_id"] or 0) if row is not None else 0


def prune_events(*, keep_rows: int = EVENTS_KEEP_ROWS, db_path: Path | None = None) -> None:
    """Оставляет только последние keep_rows событий, остальное удаляет."""
    with service_db_session(db_path) as conn:
        conn.execute(
            "DELETE FROM ws_events WHERE id <= (SELECT MAX(id) FROM ws_events) - ?",
            (max(1, keep_rows),),
        )


async def ws_events_bridge(
    broadcaster: Any,
    *,
    interval_seconds: float = 1.0,
    db_path: Path | None = None,
) -> None:
    """Рассылает события из ws_events клиентам одного воркера (P5.9).

    Каждый воркер gunicorn читает одну и ту же таблицу и рассылает события
    своим WebSocket-клиентам, поэтому уведомления работают при любом
    числе процессов. Стартует с последнего события: история не повторяется.
    """
    last_id = fetch_last_event_id(db_path)
    polls = 0
    logger.info("Мост событий WebSocket запущен (событие id > %s)", last_id)
    while True:
        try:
            events, last_id = fetch_events_after(last_id, db_path=db_path)
            for payload in events:
                await broadcaster.broadcast(payload)
            polls += 1
            if polls % 60 == 0:
                prune_events(db_path=db_path)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Ошибка моста событий WebSocket")
        await asyncio.sleep(max(0.5, interval_seconds))
