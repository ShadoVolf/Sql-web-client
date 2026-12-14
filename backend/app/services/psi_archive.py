"""Архив ПСИ | Протоколы: перенос выбранных протоколов из psidata/psidatatemp.

Обертка универсального движка row_archive для таблиц протоколов
приемо-сдаточных испытаний (владелец: «таблицы для архивирования
psidata | psidatatemp», логика похожа на Transat_Archive):

- протокол ПСИ = строка таблицы ``psidata`` + связанные строки
  ``psidatatemp`` (обе таблицы архивируются одновременно по одному
  ключу); ключ разрешуется автоматически: явная колонка, единственный
  первичный ключ psidata (если не счетчик ID/RecordID), общий
  естественный ключ обеих таблиц (ProtNum/ProtocolNum/File_ID/...),
  иначе PK/ID;
- отправка в архив: строки выбранного протокола копируются в
  ``psidata_archive`` и ``psidatatemp_archive`` и удаляются из основных
  (как add_to_Archie в Transat_Archive), только для ВЫБРАННЫХ
  протоколов;
- возврат из архива: обратное перемещение выбранных протоколов;
- таблица без колонки-ключа пропускается (как таблицы без File_ID в
  file_archive) - база с одной из таблиц тоже поддерживается.

Имена таблиц переопределяются запросом tables={"psidata": ...,
"psidata_archive": ..., "psidatatemp": ..., "psidatatemp_archive": ...}.
Журналирование: операция psi_archive_archive / psi_archive_restore в
operation_log, ошибки - error_log (источник psi_archive.*) с отправкой
в Rocket.Chat.
"""

from __future__ import annotations

from typing import Any

from app.db.adapters.base import ConnectionAdapter
from app.services.measure_files import (
    _columns_map,
    _pick,
    _resolve_table,
    ensure_measure_kind,
)
from app.services.row_archive import (
    DEFAULT_PREVIEW_LIMIT,
    MAX_PREVIEW_LIMIT,
    RowArchivePair,
    RowArchiveParams,
    preview_rows as _preview_rows,
    run_row_archive as _run_row_archive,
)

# Таблицы по умолчанию (переопределяются tables в запросе)
DEFAULT_PSI_TABLE = "psidata"
DEFAULT_PSI_ARCHIVE_TABLE = "psidata_archive"
DEFAULT_PSI_TEMP_TABLE = "psidatatemp"
DEFAULT_PSI_TEMP_ARCHIVE_TABLE = "psidatatemp_archive"

# Ограничения, переэкспортируемые в модели API
ROW_PREVIEW_DEFAULT = DEFAULT_PREVIEW_LIMIT
ROW_PREVIEW_MAX = MAX_PREVIEW_LIMIT

# Подсказки естественного ключа протокола: строки psidata и psidatatemp
# связаны общим номером/идентификатором протокола, а не собственными
# автоинкрементными ID (счетчики ID у таблиц свои). Порядок - по приоритету.
_NATURAL_KEY_HINTS: tuple[str, ...] = (
    "protnum",
    "protocolnum",
    "protocol",
    "protnumber",
    "number",
    "num",
    "fileid",
)


def _single_pk(adapter: ConnectionAdapter, table: str, database: str | None) -> str | None:
    pk = [c.name for c in adapter.list_columns(table, database=database) if c.primary_key]
    return pk[0] if len(pk) == 1 else None


def _resolve_auto_key(
    adapter: ConnectionAdapter,
    database: str | None,
    pairs: list[RowArchivePair],
    key_hint: str,
) -> str:
    """Колонка-ключ протокола для пары таблиц psidata | psidatatemp.

    Порядок: явная key_column; единственный первичный ключ psidata, если
    он не счетчик (не ID/RecordID); общий естественный ключ обеих таблиц
    (ProtNum/ProtocolNum/File_ID/...). Иначе пусто - универсальный движок
    возьмет PK/ID (тогда строки psidatatemp переносятся по совпадению
    значения ключа, задайте key_column явно для связанной пары).
    """
    if key_hint.strip():
        return key_hint.strip()
    main1 = _resolve_table(adapter, pairs[0].main_table, database)
    if main1 is None:
        return ""
    pk = _single_pk(adapter, main1, database)
    if pk and pk.casefold() not in ("id", "recordid"):
        return pk
    main2 = _resolve_table(adapter, pairs[1].main_table, database) if len(pairs) > 1 else None
    if main2 is not None:
        columns1 = _columns_map(adapter, main1, database)
        columns2 = _columns_map(adapter, main2, database)
        for hint in _NATURAL_KEY_HINTS:
            canonical = _pick(columns1, hint)
            if canonical and hint in columns2:
                return canonical
    return ""


def _pairs(tables: dict[str, str] | None) -> list[RowArchivePair]:
    """Пары «основная -> архивная» таблица протоколов ПСИ.

    Первая пара - psidata (по ней определяются ключ и предпросмотр),
    вторая - psidatatemp; строки обоих переносятся по одному ключу.
    """
    overrides = {str(k).strip().casefold(): str(v).strip() for k, v in (tables or {}).items()}
    data = (
        overrides.get("psidata")
        or overrides.get("data")
        or DEFAULT_PSI_TABLE
    )
    data_archive = (
        overrides.get("psidata_archive")
        or overrides.get("data_archive")
        or (f"{data}_archive" if data != DEFAULT_PSI_TABLE else DEFAULT_PSI_ARCHIVE_TABLE)
    )
    temp = (
        overrides.get("psidatatemp")
        or overrides.get("temp")
        or DEFAULT_PSI_TEMP_TABLE
    )
    temp_archive = (
        overrides.get("psidatatemp_archive")
        or overrides.get("temp_archive")
        or (f"{temp}_archive" if temp != DEFAULT_PSI_TEMP_TABLE else DEFAULT_PSI_TEMP_ARCHIVE_TABLE)
    )
    pairs = [RowArchivePair(main_table=data, archive_table=data_archive)]
    if temp.casefold() != data.casefold():
        pairs.append(RowArchivePair(main_table=temp, archive_table=temp_archive))
    return pairs


def preview_psi_archive(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    direction: str = "archive",
    tables: dict[str, str] | None = None,
    key_column: str = "",
    limit: int = ROW_PREVIEW_DEFAULT,
) -> dict[str, Any]:
    """Предпросмотр: карточки протоколов (archive) или архива (restore)."""
    ensure_measure_kind(kind)
    pairs = _pairs(tables)
    resolved_key = _resolve_auto_key(adapter, database, pairs, key_column)
    return _preview_rows(
        adapter,
        kind=kind,
        database=database,
        pairs=pairs,
        direction=direction,
        params=RowArchiveParams(key_column=resolved_key),
        limit=limit,
    )


def archive_protocols(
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
    """Отправляет выбранные протоколы ПСИ в архив (dry_run - только отчет)."""
    ensure_measure_kind(kind)
    pairs = _pairs(tables)
    resolved_key = _resolve_auto_key(adapter, database, pairs, key_column)
    return _run_row_archive(
        adapter,
        kind=kind,
        database=database,
        pairs=pairs,
        direction="archive",
        params=RowArchiveParams(
            row_ids=list(row_ids or []),
            key_column=resolved_key,
            auto_create=auto_create,
            stop_on_error=stop_on_error,
        ),
        dry_run=dry_run,
        user=user,
        connection_id=connection_id,
        log_source="psi_archive",
        log_action="psi_archive",
    )


def restore_protocols(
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
    """Возвращает выбранные протоколы ПСИ из архива (dry_run - только отчет)."""
    ensure_measure_kind(kind)
    pairs = _pairs(tables)
    resolved_key = _resolve_auto_key(adapter, database, pairs, key_column)
    return _run_row_archive(
        adapter,
        kind=kind,
        database=database,
        pairs=pairs,
        direction="restore",
        params=RowArchiveParams(
            row_ids=list(row_ids or []),
            key_column=resolved_key,
            stop_on_error=stop_on_error,
        ),
        dry_run=dry_run,
        user=user,
        connection_id=connection_id,
        log_source="psi_archive",
        log_action="psi_archive",
    )


__all__ = [
    "DEFAULT_PSI_ARCHIVE_TABLE",
    "DEFAULT_PSI_TABLE",
    "DEFAULT_PSI_TEMP_ARCHIVE_TABLE",
    "DEFAULT_PSI_TEMP_TABLE",
    "ROW_PREVIEW_DEFAULT",
    "ROW_PREVIEW_MAX",
    "archive_protocols",
    "preview_psi_archive",
    "restore_protocols",
]
