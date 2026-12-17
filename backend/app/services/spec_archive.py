"""Архив спецификаций: перенос выбранных строк specification в архив.

Обертка универсального движка row_archive для таблицы спецификаций
(владелец: «в архив идут только выбранные спецификации»):

- спецификация = строка таблицы ``specification`` (имя настраивается,
  по умолчанию specification), ключ - SpecID/ID/первичный ключ;
- отправка в архив: строки копируются в ``specification_archive`` и
  удаляются из основной (как add_to_Archie в Transat_Archive), но только
  для ВЫБРАННЫХ строк - автоматического отбора по возрасту нет;
- возврат из архива: обратное перемещение выбранных строк;
- предпросмотр: карточки строк (ключ + колонки-метки) без изменений БД.

Имена таблиц переопределяются запросом tables={"specification": ...,
"archive": ...} (как tables в file_archive). Журналирование: операция
spec_archive_archive / spec_archive_restore в operation_log, ошибки -
error_log (источник spec_archive.*) с отправкой в Rocket.Chat.
"""

from __future__ import annotations

from typing import Any

from app.db.adapters.base import ConnectionAdapter
from app.services.measure_files import ensure_measure_kind
from app.services.row_archive import (
    DEFAULT_PREVIEW_LIMIT,
    MAX_PREVIEW_LIMIT,
    RowArchivePair,
    RowArchiveParams,
)
from app.services.row_archive import preview_rows as _preview_rows
from app.services.row_archive import run_row_archive as _run_row_archive

# Таблицы по умолчанию (переопределяются tables в запросе)
DEFAULT_SPEC_TABLE = "specification"
DEFAULT_SPEC_ARCHIVE_TABLE = "specification_archive"

# Ограничения, переэкспортируемые в модели API
ROW_PREVIEW_DEFAULT = DEFAULT_PREVIEW_LIMIT
ROW_PREVIEW_MAX = MAX_PREVIEW_LIMIT


def _pairs(tables: dict[str, str] | None) -> list[RowArchivePair]:
    """Пара «основная -> архивная» таблица спецификаций."""
    overrides = {str(k).strip().casefold(): str(v).strip() for k, v in (tables or {}).items()}
    main = overrides.get("specification") or overrides.get("main") or DEFAULT_SPEC_TABLE
    archive = (
        overrides.get("archive")
        or overrides.get("specification_archive")
        or (f"{main}_archive" if main != DEFAULT_SPEC_TABLE else DEFAULT_SPEC_ARCHIVE_TABLE)
    )
    return [RowArchivePair(main_table=main, archive_table=archive)]


def preview_spec_archive(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    direction: str = "archive",
    tables: dict[str, str] | None = None,
    key_column: str = "",
    limit: int = ROW_PREVIEW_DEFAULT,
) -> dict[str, Any]:
    """Предпросмотр: карточки строк спецификаций (archive) или архива (restore)."""
    ensure_measure_kind(kind)
    return _preview_rows(
        adapter,
        kind=kind,
        database=database,
        pairs=_pairs(tables),
        direction=direction,
        params=RowArchiveParams(key_column=key_column),
        limit=limit,
    )


def archive_specifications(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    tables: dict[str, str] | None = None,
    key_column: str = "",
    row_ids: list[Any] | None = None,
    dry_run: bool = False,
    auto_create: bool = False,
    stop_on_error: bool = False,
    user: str = "anonymous",
    connection_id: int | None = None,
) -> dict[str, Any]:
    """Отправляет выбранные спецификации в архив (dry_run - только отчет)."""
    ensure_measure_kind(kind)
    return _run_row_archive(
        adapter,
        kind=kind,
        database=database,
        pairs=_pairs(tables),
        direction="archive",
        params=RowArchiveParams(
            row_ids=list(row_ids or []),
            key_column=key_column,
            auto_create=auto_create,
            stop_on_error=stop_on_error,
        ),
        dry_run=dry_run,
        user=user,
        connection_id=connection_id,
        log_source="spec_archive",
        log_action="spec_archive",
    )


def restore_specifications(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    tables: dict[str, str] | None = None,
    key_column: str = "",
    row_ids: list[Any] | None = None,
    dry_run: bool = False,
    stop_on_error: bool = False,
    user: str = "anonymous",
    connection_id: int | None = None,
) -> dict[str, Any]:
    """Возвращает выбранные спецификации из архива (dry_run - только отчет)."""
    ensure_measure_kind(kind)
    return _run_row_archive(
        adapter,
        kind=kind,
        database=database,
        pairs=_pairs(tables),
        direction="restore",
        params=RowArchiveParams(
            row_ids=list(row_ids or []),
            key_column=key_column,
            stop_on_error=stop_on_error,
        ),
        dry_run=dry_run,
        user=user,
        connection_id=connection_id,
        log_source="spec_archive",
        log_action="spec_archive",
    )


__all__ = [
    "DEFAULT_SPEC_ARCHIVE_TABLE",
    "DEFAULT_SPEC_TABLE",
    "ROW_PREVIEW_DEFAULT",
    "ROW_PREVIEW_MAX",
    "archive_specifications",
    "preview_spec_archive",
    "restore_specifications",
]
