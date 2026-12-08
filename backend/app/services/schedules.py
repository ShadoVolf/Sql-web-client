"""Расписания заданий: однократный запуск, cron-выражение, интервал (P5.2).

Формат хранения schedule_value:
- once:    дата-время ISO 8601 со смещением зоны планировщика,
           например "2030-01-01T12:00:00+03:00";
- cron:    выражение из 5 полей (минута час день месяц день недели), "*/5 * * * *";
- interval: интервал в секундах, "900".

next_run хранится в UTC в формате ISO 8601: "2030-01-01T09:00:00+00:00".
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from apscheduler.triggers.cron import CronTrigger

from app.core.config import get_settings
from app.core.errors import AppError

MIN_INTERVAL_SECONDS = 1
MAX_INTERVAL_SECONDS = 366 * 24 * 3600  # примерно год


def _schedule_error(message: str) -> AppError:
    return AppError(code="invalid_schedule_value", message=message, http_status=400)


def get_scheduler_timezone() -> ZoneInfo:
    """Зона планировщика из настроек (SCHEDULER_TIMEZONE)."""
    name = get_settings().scheduler_timezone
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise AppError(
            code="invalid_timezone",
            message=f"Неизвестный часовой пояс планировщика: {name!r}",
            http_status=500,
        ) from exc


def parse_once_value(value: str, *, tz: ZoneInfo | None = None) -> datetime:
    """Разбирает дату-время однократного запуска и возвращает момент в UTC."""
    zone = tz if tz is not None else get_scheduler_timezone()
    text = value.strip().replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise _schedule_error(
            "schedule_value (once): ожидается дата-время в формате "
            "YYYY-MM-DDTHH:MM[:SS], например 2030-01-01T12:00"
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=zone)
    return parsed.astimezone(UTC)


def parse_interval_value(value: str) -> int:
    """Разбирает интервал в секундах."""
    text = value.strip()
    try:
        seconds = int(text)
    except ValueError as exc:
        raise _schedule_error(
            "schedule_value (interval): ожидается целое число секунд, например 900"
        ) from exc
    if not MIN_INTERVAL_SECONDS <= seconds <= MAX_INTERVAL_SECONDS:
        raise _schedule_error(
            f"schedule_value (interval): интервал должен быть от {MIN_INTERVAL_SECONDS} "
            f"до {MAX_INTERVAL_SECONDS} секунд"
        )
    return seconds


def parse_cron_value(value: str, *, tz: ZoneInfo | None = None) -> CronTrigger:
    """Проверяет cron-выражение из 5 полей и возвращает триггер."""
    zone = tz if tz is not None else get_scheduler_timezone()
    text = " ".join(value.strip().split())
    try:
        return CronTrigger.from_crontab(text, timezone=zone)
    except ValueError as exc:
        raise _schedule_error(
            "schedule_value (cron): ожидается выражение из 5 полей "
            "(минута час день месяца день недели), например '0 3 * * *'"
        ) from exc


def validate_schedule_value(
    schedule_type: str,
    value: str,
    *,
    tz: ZoneInfo | None = None,
) -> str:
    """Проверяет значение расписания и возвращает его нормализованную форму."""
    if schedule_type == "once":
        moment = parse_once_value(value, tz=tz)
        return moment.astimezone(tz or get_scheduler_timezone()).isoformat(timespec="seconds")
    if schedule_type == "cron":
        parse_cron_value(value, tz=tz)
        return " ".join(value.strip().split())
    if schedule_type == "interval":
        return str(parse_interval_value(value))
    raise AppError(
        code="invalid_schedule_type",
        message=f"Неизвестный тип расписания: {schedule_type!r}",
        http_status=400,
    )


def ensure_once_in_future(value: str, *, tz: ZoneInfo | None = None) -> None:
    """Запрещает создавать однократные задания с прошедшим временем запуска."""
    moment = parse_once_value(value, tz=tz)
    if moment <= datetime.now(UTC):
        raise _schedule_error(
            "schedule_value (once): время запуска уже прошло, укажите будущее время"
        )


def compute_next_run(
    schedule_type: str,
    value: str,
    *,
    tz: ZoneInfo | None = None,
    from_time: datetime | None = None,
) -> datetime:
    """Вычисляет следующий момент запуска (aware datetime в UTC)."""
    zone = tz if tz is not None else get_scheduler_timezone()
    now = from_time or datetime.now(UTC)
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    if schedule_type == "once":
        return parse_once_value(value, tz=zone)
    if schedule_type == "cron":
        trigger = parse_cron_value(value, tz=zone)
        nxt = trigger.get_next_fire_time(None, now)
        if nxt is None:  # не бывает для валидного cron, но защита не помешает
            raise _schedule_error("schedule_value (cron): не удалось вычислить следующий запуск")
        return nxt.astimezone(UTC)
    if schedule_type == "interval":
        seconds = parse_interval_value(value)
        return (now + timedelta(seconds=seconds)).astimezone(UTC)
    raise AppError(
        code="invalid_schedule_type",
        message=f"Неизвестный тип расписания: {schedule_type!r}",
        http_status=400,
    )


def format_next_run(moment: datetime) -> str:
    """Формат next_run для хранения в БД: ISO 8601 в UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC).isoformat(timespec="seconds")
