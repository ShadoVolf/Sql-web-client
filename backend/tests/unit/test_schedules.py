"""Тесты расписаний заданий: once, cron, интервал, вычисление next_run (P5.2)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.core.errors import AppError
from app.services.schedules import (
    compute_next_run,
    ensure_once_in_future,
    format_next_run,
    parse_cron_value,
    parse_once_value,
    validate_schedule_value,
)

MSK = ZoneInfo("Europe/Moscow")


# ---------- once ----------


def test_parse_once_naive_interpreted_in_scheduler_tz() -> None:
    # 12:00 по Москве = 09:00 UTC
    moment = parse_once_value("2030-01-01T12:00", tz=MSK)
    assert moment == datetime(2030, 1, 1, 9, 0, tzinfo=UTC)


def test_parse_once_with_space_separator_and_seconds() -> None:
    moment = parse_once_value("2030-06-15 23:59:30", tz=MSK)
    assert moment == datetime(2030, 6, 15, 20, 59, 30, tzinfo=UTC)


def test_parse_once_with_explicit_offset() -> None:
    moment = parse_once_value("2030-01-01T15:00:00+05:00", tz=MSK)
    assert moment == datetime(2030, 1, 1, 10, 0, tzinfo=UTC)


def test_parse_once_with_z_suffix() -> None:
    moment = parse_once_value("2030-01-01T12:00:00Z", tz=MSK)
    assert moment == datetime(2030, 1, 1, 12, 0, tzinfo=UTC)


def test_parse_once_rejects_garbage() -> None:
    with pytest.raises(AppError) as err:
        parse_once_value("завтра", tz=MSK)
    assert err.value.code == "invalid_schedule_value"


def test_ensure_once_in_future_rejects_past() -> None:
    with pytest.raises(AppError) as err:
        ensure_once_in_future("2000-01-01T12:00", tz=MSK)
    assert "уже прошло" in err.value.message


def test_ensure_once_in_future_accepts_future() -> None:
    future = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    ensure_once_in_future(future, tz=MSK)


def test_validate_once_normalizes_with_offset() -> None:
    normalized = validate_schedule_value("once", "2030-01-01T12:00", tz=MSK)
    assert normalized == "2030-01-01T12:00:00+03:00"


# ---------- cron ----------


def test_validate_cron_normalizes_whitespace() -> None:
    normalized = validate_schedule_value("cron", "  0    3   *  *  * ", tz=MSK)
    assert normalized == "0 3 * * *"


def test_validate_cron_rejects_wrong_field_count() -> None:
    with pytest.raises(AppError) as err:
        validate_schedule_value("cron", "0 3 * *", tz=MSK)
    assert err.value.code == "invalid_schedule_value"


def test_validate_cron_rejects_bad_values() -> None:
    with pytest.raises(AppError):
        validate_schedule_value("cron", "99 * * * *", tz=MSK)


def test_parse_cron_returns_trigger() -> None:
    trigger = parse_cron_value("30 2 * * 1", tz=MSK)
    assert trigger is not None


# ---------- interval ----------


def test_validate_interval_normalizes() -> None:
    assert validate_schedule_value("interval", " 900 ") == "900"


def test_validate_interval_rejects_non_numeric() -> None:
    with pytest.raises(AppError) as err:
        validate_schedule_value("interval", "hourly")
    assert err.value.code == "invalid_schedule_value"


def test_validate_interval_rejects_zero_and_negative() -> None:
    with pytest.raises(AppError):
        validate_schedule_value("interval", "0")
    with pytest.raises(AppError):
        validate_schedule_value("interval", "-60")


# ---------- compute_next_run ----------


def test_compute_next_run_once_returns_parsed_moment() -> None:
    moment = compute_next_run("once", "2030-01-01T12:00:00+03:00", tz=MSK)
    assert moment == datetime(2030, 1, 1, 9, 0, tzinfo=UTC)


def test_compute_next_run_interval_from_time() -> None:
    base = datetime(2030, 1, 1, 0, 0, tzinfo=UTC)
    moment = compute_next_run("interval", "900", tz=MSK, from_time=base)
    assert moment == base + timedelta(seconds=900)


def test_compute_next_run_cron_after_time() -> None:
    # 0 3 * * * в Москве: после 2030-01-01T04:00 UTC следующий запуск -
    # 03 января? Нет: 03:00 MSK = 00:00 UTC следующих суток.
    base = datetime(2030, 1, 1, 5, 0, tzinfo=UTC)  # 08:00 MSK 1 января
    moment = compute_next_run("cron", "0 3 * * *", tz=MSK, from_time=base)
    # 1 января 03:00 MSK уже прошло (было в 00:00 UTC), следующий - 2 января
    assert moment == datetime(2030, 1, 2, 0, 0, tzinfo=UTC)


def test_format_next_run_utc_iso() -> None:
    text = format_next_run(datetime(2030, 1, 1, 9, 0, 30, tzinfo=UTC))
    assert text == "2030-01-01T09:00:30+00:00"


# ---------- Интеграция с CRUD заданий ----------


def test_create_job_sets_next_run(tmp_path: Path) -> None:
    import sqlite3

    from app.core.config import get_settings
    from app.db.init_db import apply_schema
    from app.services.connections import create_connection
    from app.services.jobs import create_job, update_job

    db_path = tmp_path / "service.db"
    setup = sqlite3.connect(db_path)
    try:
        apply_schema(setup)
        setup.commit()
    finally:
        setup.close()
    stored = create_connection(
        "sched-test", "sqlite", {"file_path": str(tmp_path / "target.db")}, db_path=db_path
    )

    # interval: next_run = now + 60s
    job = create_job(
        name="every-minute",
        type="query",
        connection_id=stored.id,
        payload={"sql": "SELECT 1"},
        schedule_type="interval",
        schedule_value="60",
        db_path=db_path,
    )
    assert job.schedule_value == "60"
    assert job.next_run is not None
    parsed_next = datetime.fromisoformat(job.next_run)
    delta = parsed_next - datetime.now(UTC)
    assert timedelta(seconds=30) < delta <= timedelta(seconds=90)

    # Выключение задания обнуляет next_run
    disabled = update_job(job.id, enabled=False, db_path=db_path)
    assert disabled.enabled is False
    assert disabled.next_run is None

    # Включение восстанавливает next_run
    enabled = update_job(job.id, enabled=True, db_path=db_path)
    assert enabled.next_run is not None

    # once в прошлом отклоняется
    with pytest.raises(AppError) as err:
        create_job(
            name="past-once",
            type="query",
            connection_id=stored.id,
            payload={"sql": "SELECT 1"},
            schedule_type="once",
            schedule_value="2000-01-01T00:00",
            db_path=db_path,
        )
    assert "уже прошло" in err.value.message

    # cron с некорректным выражением отклоняется
    with pytest.raises(AppError):
        create_job(
            name="bad-cron",
            type="query",
            connection_id=stored.id,
            payload={"sql": "SELECT 1"},
            schedule_type="cron",
            schedule_value="not-a-cron",
            db_path=db_path,
        )
    get_settings.cache_clear()
