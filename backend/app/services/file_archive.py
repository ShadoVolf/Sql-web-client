"""Архивация файлов установок и возврат из архива (по образцу Transat_Archive).

Переносит в веб-клиент логику проекта Transat_Archive (Move_To_Archive.py,
Set_FIles_Archive_Attribute.py):

- файл установки = строка журнала ``saunders`` (File_ID, Machine, Archive) +
  метаданные ``files`` (ID = File_ID, Archive) + строки данных в таблицах
  типа установки (``transat``/``KH7700``/``crystal data``/...);
- отправка в архив: строки данных копируются из основных таблиц в
  ``<таблица>_archive``, удаляются из основных, журнал и метаданные получают
  ``Archive = 1`` (файл остается видимым в журнале, данные читаются из
  архива - см. measure_files._resolve_data_table);
- возврат из архива: обратное перемещение строк и сброс флага ``Archive = 0``;
- Saunders (W2200) переносит все таблицы файла (crystal data,
  configuration, setup data, setup file headers, temperature table,
  post process data), Transat - transat + таблицы драйвера TTS100.

Отличия от Transat_Archive (безопасность и наблюдаемость):

- каждая операция идет параметрами (значения не интерполируются в SQL),
  идентификаторы экранируются по диалекту источника;
- перемещение одного файла - одна транзакция: сбой откатывает только этот
  файл, остальные обрабатываются (as Transat: прогон продолжает работу);
- все операции пишутся в operation_log, ошибки - в error_log (category
  ``file_archive``) с автоматической отправкой в Rocket.Chat (services/audit);
- автоматизация: старше N месяцев (older_than_months) и/или оставить N
  свежих файлов в основной таблице (keep_last), запуск вручную или
  заданием планировщика типа ``file_archive`` (services/jobs).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ConnectionAdapter, ReadOnlyViolationError
from app.services.audit import log_error, log_operation
from app.services.measure_files import (
    SAUNDERS_NATIVE_TABLES,
    TYPE_DATA_TABLES,
    TYPE_DRIVER_TABLES,
    MeasureTableConfig,
    _columns_map,
    _fold_type,
    _load_machines,
    _normalize_file_id,
    _pick,
    _resolve_table,
    _table_config,
)
from app.services.sql_dialect import placeholder, qualify_table, quote_ident
from app.services.tables import json_safe

logger = logging.getLogger(__name__)

# Колонки-счетчики строк (автоинкремент): при копировании не переносятся,
# архивная/основная таблица назначает свои значения - как drop_str
# ('ID'/'RecordID') в Transat_Archive.FUNC_DATA.add_to_Archie.
_ID_COLUMN_NAMES = frozenset({"id", "recordid"})

# Ограничения параметров (валидируются и в Pydantic-моделях API)
MAX_OLDER_THAN_MONTHS = 1200
MAX_KEEP_LAST = 1_000_000


@dataclass(slots=True)
class FileArchiveParams:
    """Параметры отбора файлов для архивации.

    older_than_months=0 - возраст не учитывается; keep_last=0 - не оставлять
    свежие файлы (архивировать всех кандидатов). file_ids задает явный список
    файлов (ручной режим) - возраст и keep_last тогда не применяются.
    """

    older_than_months: int = 0
    keep_last: int = 0
    machine_name: str = ""
    machine_type: str = ""
    file_ids: list[Any] = field(default_factory=list)
    tables: dict[str, str] | None = None
    auto_create: bool = False
    stop_on_error: bool = False


@dataclass(slots=True)
class ArchiveCandidate:
    """Кандидат на перемещение (строка журнала saunders)."""

    file_id: Any
    filename: str
    date: Any = None
    machine_name: str | None = None
    machine_type: str | None = None
    machine_ip: str | None = None
    archive: Any = 0
    reason: str = ""


@dataclass(slots=True)
class FileMoveOutcome:
    """Итог перемещения одного файла."""

    file_id: Any
    filename: str
    machine_name: str | None = None
    machine_type: str | None = None
    moved: bool = False
    rows: int = 0
    tables: dict[str, int] = field(default_factory=dict)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "file_id": self.file_id,
            "filename": self.filename,
            "machine_name": self.machine_name,
            "machine_type": self.machine_type,
            "moved": self.moved,
            "rows": self.rows,
            "tables": self.tables,
            "error": self.error,
        }


@dataclass(slots=True)
class FileArchiveResult:
    """Сводка прогона архивации/восстановления."""

    direction: str  # 'archive' | 'restore'
    dry_run: bool = False
    candidates: list[ArchiveCandidate] = field(default_factory=list)
    outcomes: list[FileMoveOutcome] = field(default_factory=list)
    moved: int = 0
    failed: int = 0
    rows: int = 0
    older_than_months: int = 0
    keep_last: int = 0
    cutoff: str | None = None
    duration_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction,
            "dry_run": self.dry_run,
            "candidates": [
                {
                    "file_id": c.file_id,
                    "filename": c.filename,
                    "date": c.date,
                    "machine_name": c.machine_name,
                    "machine_type": c.machine_type,
                    "machine_ip": c.machine_ip,
                    "archive": c.archive,
                    "reason": c.reason,
                }
                for c in self.candidates
            ],
            "outcomes": [o.as_dict() for o in self.outcomes],
            "moved": self.moved,
            "failed": self.failed,
            "rows": self.rows,
            "older_than_months": self.older_than_months,
            "keep_last": self.keep_last,
            "cutoff": self.cutoff,
            "duration_ms": self.duration_ms,
        }


# ---------- Вспомогательные функции ----------


def _months_before(moment: datetime, months: int) -> datetime:
    """Момент N месяцев назад (без dateutil: арифметика год/месяц)."""
    total = moment.year * 12 + moment.month - 1 - months
    year, month = divmod(total, 12)
    month += 1
    day = min(moment.day, _days_in_month(year, month))
    return moment.replace(year=year, month=month, day=day)


def _days_in_month(year: int, month: int) -> int:
    if month == 12:
        nxt = datetime(year + 1, 1, 1)
    else:
        nxt = datetime(year, month + 1, 1)
    return (nxt - datetime(year, month, 1)).days


def _parse_file_date(value: Any) -> datetime | None:
    """Дата файла в datetime (или None, если не разобрана).

    Строки 'YYYY-MM-DD[ HH:MM:SS]' сортируются лексикографически корректно,
    но для сравнения с границей надежнее разобрать в datetime.
    """
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(text[: len(fmt) + 2], fmt)
        except ValueError:
            continue
    try:
        return datetime.strptime(text[:10], "%Y-%m-%d")
    except ValueError:
        return None


def _archive_table_pairs(type_key: str) -> list[tuple[str, str]]:
    """Пары «основная таблица -> архивная» для типа установки.

    Saunders (W2200) переносит все таблицы файла, Transat - классическую
    таблицу и таблицы драйвера TTS100 (как в Transat_Archive /
    measure_files._deletion_data_tables). Пары с main == archive
    (ТЧХ2200) не возвращаются: данные лежат в одной таблице, переносится
    только флаг Archive.
    """
    pairs: list[tuple[str, str]] = []
    spec = TYPE_DATA_TABLES.get(type_key)
    if spec:
        pairs.append((spec["table"], spec["archive"]))
    if type_key == "transat":
        # Таблицы драйвера MDTWrite_1: данные пишутся в TTS100/TTS100_archive,
        # а не в классическую transat (задача 6.3). Сам TTS100_archive -
        # уже архив, пара для него не строится.
        for candidate in TYPE_DRIVER_TABLES.get(type_key, ()):
            if not candidate.casefold().endswith("_archive"):
                pairs.append((candidate, f"{candidate}_archive"))
    if type_key == "saunders":
        for db_name, _file_name in SAUNDERS_NATIVE_TABLES:
            pairs.append((db_name, f"{db_name}_archive"))
    unique: list[tuple[str, str]] = []
    for pair in pairs:
        if pair[0] != pair[1] and pair not in unique:
            unique.append(pair)
    return unique


def _copy_columns(
    kind: str,
    main_columns: dict[str, str],
    archive_columns: dict[str, str],
    archive_pk: str | None,
) -> list[str]:
    """Общие колонки пары таблиц для INSERT ... SELECT.

    Колонка-счетчик (ID/RecordID)_archive исключается: архивная таблица
    назначает собственные значения - как drop_str в Transat_Archive.
    """
    columns = [name for folded, name in main_columns.items() if folded in archive_columns]
    if archive_pk and archive_pk.casefold() in _ID_COLUMN_NAMES:
        columns = [name for name in columns if name != archive_pk]
    return columns


def _table_pk(adapter: ConnectionAdapter, table: str, database: str | None) -> str | None:
    """Единственная первичная колонка таблицы (иначе None)."""
    pk = [c.name for c in adapter.list_columns(table, database=database) if c.primary_key]
    return pk[0] if len(pk) == 1 else None


def _create_archive_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    main_table: str,
    archive_table: str,
) -> None:
    """Создает архивную таблицу по образцу основной (auto_create=True).

    MySQL: CREATE TABLE ... LIKE - точная копия структуры с ключами.
    SQLite/MSSQL: копия без ключей (SELECT ... WHERE 0) - для хранения
    архивных строк достаточно, первичный ключ назначается при надобности
    вручную. Существующая таблица не трогается.
    """
    main_qualified = qualify_table(kind, main_table, database=database)
    archive_qualified = qualify_table(kind, archive_table, database=database)
    if kind == "mysql":
        sql = f"CREATE TABLE {archive_qualified} LIKE {main_qualified}"
    elif kind == "mssql":
        sql = f"SELECT * INTO {archive_qualified} FROM {main_qualified} WHERE 1 = 0"
    else:
        sql = f"CREATE TABLE {archive_qualified} AS SELECT * FROM {main_qualified} WHERE 1 = 0"
    adapter.execute(sql)


def _load_journal(
    adapter: ConnectionAdapter,
    kind: str,
    database: str | None,
    cfg: MeasureTableConfig,
    *,
    archive_only: bool,
    machine_ips: set[str] | None,
    file_ids: list[Any] | None,
) -> list[dict[str, Any]]:
    """Строки журнала файлов (saunders) с фильтрами направления.

    archive_only=True - только архивные (Archive <> 0, для возврата),
    False - только неархивные (Archive = 0, для отправки).
    """
    table = _resolve_table(adapter, cfg.file_log, database)
    if table is None:
        raise AppError(
            code="file_archive_table_missing",
            message=f"Таблица журнала файлов '{cfg.file_log}' не найдена в базе",
            http_status=404,
        )
    columns = _columns_map(adapter, table, database)
    file_id_col = _pick(columns, "File_ID")
    name_col = _pick(columns, "FileName")
    date_col = _pick(columns, "Date")
    machine_col = _pick(columns, "Machine")
    archive_col = _pick(columns, "Archive")
    if not file_id_col:
        raise AppError(
            code="file_archive_column_missing",
            message=f"В таблице '{table}' нет колонки 'File_ID'",
            http_status=400,
        )
    select_cols = [
        col for col in (file_id_col, name_col, date_col, machine_col, archive_col) if col
    ]
    where_parts: list[str] = []
    params: list[Any] = []
    ph = placeholder(kind)
    if archive_col:
        if archive_only:
            where_parts.append(f"{quote_ident(kind, archive_col)} <> {ph}")
            params.append(0)
        else:
            where_parts.append(f"COALESCE({quote_ident(kind, archive_col)}, 0) = {ph}")
            params.append(0)
    if machine_ips is not None:
        if not machine_ips:
            return []
        in_sql = ", ".join(ph for _ in machine_ips)
        where_parts.append(f"{quote_ident(kind, machine_col)} IN ({in_sql})")
        params.extend(machine_ips)
    if file_ids:
        wanted = [_normalize_file_id(v) for v in file_ids]
        in_sql = ", ".join(ph for _ in wanted)
        where_parts.append(f"{quote_ident(kind, file_id_col)} IN ({in_sql})")
        params.extend(wanted)
    qualified = qualify_table(kind, table, database=database)
    where_sql = (" WHERE " + " AND ".join(where_parts)) if where_parts else ""
    order_parts = [
        f"{quote_ident(kind, machine_col)} ASC" if machine_col else None,
        f"{quote_ident(kind, file_id_col)} ASC",
    ]
    order_sql = " ORDER BY " + ", ".join(part for part in order_parts if part)
    sql = (
        f"SELECT {', '.join(quote_ident(kind, col) for col in select_cols)} "
        f"FROM {qualified}{where_sql}{order_sql}"
    )
    result = adapter.select(sql, params or None)
    names = [str(n).casefold() for n in (result.columns or select_cols)]

    def cell(row: tuple, wanted: str | None) -> Any:
        if not wanted:
            return None
        pos = names.index(wanted.casefold()) if wanted.casefold() in names else None
        return row[pos] if pos is not None and pos < len(row) else None

    rows: list[dict[str, Any]] = []
    for row in result.rows:
        rows.append(
            {
                "file_id": cell(row, file_id_col),
                "filename": str(cell(row, name_col) or "") if name_col else "",
                "date": json_safe(cell(row, date_col)) if date_col else None,
                "date_raw": cell(row, date_col),
                "machine": str(cell(row, machine_col) or "") if machine_col else "",
                "archive": cell(row, archive_col) if archive_col else 0,
            }
        )
    return rows


def _machines_for_params(
    adapter: ConnectionAdapter,
    kind: str,
    database: str | None,
    cfg: MeasureTableConfig,
    params: FileArchiveParams,
) -> list[Any]:
    """Установки, попадающие под фильтры параметров (объекты _Machine)."""
    machines = _load_machines(adapter, kind, database, cfg, only_measure=False)
    if params.machine_name:
        machines = [m for m in machines if m.name == params.machine_name]
        if not machines:
            raise AppError(
                code="file_archive_machine_not_found",
                message=f"Установка '{params.machine_name}' не найдена в справочнике",
                http_status=404,
            )
    if params.machine_type:
        wanted = _fold_type(params.machine_type)
        machines = [m for m in machines if _fold_type(m.type) == wanted]
        if not machines:
            raise AppError(
                code="file_archive_machine_not_found",
                message=f"Установки типа '{params.machine_type}' не найдены",
                http_status=404,
            )
    return machines


def _collect_candidates(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    direction: str,
    params: FileArchiveParams,
) -> tuple[list[ArchiveCandidate], list[Any], str | None]:
    """Отбирает файлы для перемещения в направлении direction.

    Возвращает (кандидаты, машины-объекты, текст границы возраста).
    Ручной режим (file_ids) выбирает строки журнала по списку без
    возрастного фильтра и keep_last.
    """
    cfg = _table_config(params.tables)
    machines = _machines_for_params(adapter, kind, database, cfg, params)
    by_ip = {m.ip: m for m in machines if m.ip}

    manual = bool(params.file_ids)
    machine_ips = None if manual or not by_ip else set(by_ip)
    journal = _load_journal(
        adapter,
        kind,
        database,
        cfg,
        archive_only=(direction == "restore"),
        machine_ips=machine_ips,
        file_ids=params.file_ids if manual else None,
    )

    cutoff: datetime | None = None
    cutoff_text: str | None = None
    if params.older_than_months > 0:
        cutoff = _months_before(datetime.now(), params.older_than_months)
        cutoff_text = cutoff.strftime("%Y-%m-%d %H:%M:%S")

    # Группировка по установке: keep_last защищает N свежих файлов каждой
    # установки (как len(files) - 500 в Move_To_Archive.py)
    by_machine: dict[str, list[dict[str, Any]]] = {}
    for row in journal:
        by_machine.setdefault(row["machine"], []).append(row)

    candidates: list[ArchiveCandidate] = []
    for machine_ip in sorted(by_machine):
        rows = by_machine[machine_ip]
        if direction == "archive" and not manual:
            # свежие первыми: дата по убыванию, нераспознанная дата - старее
            rows = sorted(
                rows, key=lambda r: _parse_file_date(r["date_raw"]) or datetime.min, reverse=True
            )
        machine = by_ip.get(machine_ip)
        for index, row in enumerate(rows):
            reason_parts: list[str] = []
            if direction == "restore":
                # Возврат: возраст и keep_last не применяются - вернуться
                # могут все архивные файлы под фильтрами установки
                reason_parts.append("в архиве" if not manual else "выбран вручную")
            elif manual:
                reason_parts.append("выбран вручную")
            else:
                if params.keep_last > 0 and index < params.keep_last:
                    continue  # защищен: входит в N свежих файлов установки
                if cutoff is not None:
                    when = _parse_file_date(row["date_raw"])
                    if when is not None and when >= cutoff:
                        continue  # моложе границы
                    if when is None:
                        reason_parts.append("дата не распознана")
                if params.keep_last > 0:
                    reason_parts.append(f"за пределами {params.keep_last} свежих")
                if cutoff is not None:
                    reason_parts.append(f"старше {params.older_than_months} мес.")
            candidates.append(
                ArchiveCandidate(
                    file_id=row["file_id"],
                    filename=row["filename"],
                    date=row["date"],
                    machine_name=machine.name if machine else None,
                    machine_type=machine.type if machine else None,
                    machine_ip=machine_ip or None,
                    archive=row["archive"],
                    reason="; ".join(reason_parts),
                )
            )
    candidates.sort(key=lambda c: (str(c.machine_name or ""), str(c.file_id)))
    return candidates, machines, cutoff_text


# ---------- Перемещение строк данных ----------


def _move_file_rows(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    type_key: str,
    file_id: Any,
    direction: str,
    auto_create: bool,
) -> tuple[int, dict[str, int]]:
    """Переносит строки данных одного файла между основной и архивной таблицами.

    direction='archive' - INSERT INTO <archive> SELECT ... FROM <main>,
    затем DELETE FROM <main>; 'restore' - обратное направление. Возвращает
    (число строк, словарь «таблица -> строк»). Вызывается внутри транзакции.
    """
    ph = placeholder(kind)
    value = _normalize_file_id(file_id)
    total = 0
    per_table: dict[str, int] = {}
    # Дедупликация пар по каноническим именам: в БД без учета регистра
    # (SQLite, MySQL с lower_case_table_names) tts100_archive и
    # TTS100_archive - одна таблица, пара транзитная строится один раз
    seen_pairs: set[tuple[str, str]] = set()
    for main_table, archive_table in _archive_table_pairs(type_key):
        source_table = main_table if direction == "archive" else archive_table
        target_table = archive_table if direction == "archive" else main_table
        source_resolved = _resolve_table(adapter, source_table, database)
        if source_resolved is None:
            continue  # таблицы-источника нет - строк файла там быть не может
        target_probe = _resolve_table(adapter, target_table, database)
        pair_key = (source_resolved.casefold(), target_probe.casefold() if target_probe else "")
        if pair_key in seen_pairs and target_probe is not None:
            continue
        if target_probe is not None:
            seen_pairs.add(pair_key)
        target_resolved = target_probe
        source_columns = _columns_map(adapter, source_resolved, database)
        source_key = _pick(source_columns, "File_ID")
        if not source_key:
            continue  # таблица без привязки к File_ID не относится к файлу
        # Строк файла в источнике нет - пара не участвует в перемещении:
        # таблица-приёмник не требуется (и может отсутствовать - например,
        # TTS100 в базе, где драйвер пишет только в классическую transat)
        source_qualified = qualify_table(kind, source_resolved, database=database)
        count_stmt = adapter.select(
            f"SELECT COUNT(*) FROM {source_qualified} "
            f"WHERE {quote_ident(kind, source_key)} = {ph}",
            [value],
        )
        source_rows = int(count_stmt.rows[0][0]) if count_stmt.rows else 0
        if source_rows == 0:
            continue
        target_resolved = _resolve_table(adapter, target_table, database)
        if target_resolved is None:
            if not auto_create:
                raise AppError(
                    code="file_archive_table_missing",
                    message=(
                        f"Таблица-приемник '{target_table}' не найдена "
                        f"(тип установки '{type_key}', строк к переносу: {source_rows}); "
                        "создайте её или включите auto_create"
                    ),
                    http_status=400,
                )
            _create_archive_table(
                adapter,
                kind=kind,
                database=database,
                main_table=source_resolved,
                archive_table=target_table,
            )
            target_resolved = _resolve_table(adapter, target_table, database)
            if target_resolved is None:
                raise AppError(
                    code="file_archive_table_missing",
                    message=f"Не удалось создать таблицу-приемник '{target_table}'",
                    http_status=500,
                )

        target_columns = _columns_map(adapter, target_resolved, database)
        target_key = _pick(target_columns, "File_ID")
        if not target_key:
            continue
        target_pk = _table_pk(adapter, target_resolved, database)
        columns = _copy_columns(kind, source_columns, target_columns, target_pk)
        if not columns:
            continue
        column_sql = ", ".join(quote_ident(kind, name) for name in columns)
        target_qualified = qualify_table(kind, target_resolved, database=database)
        moved = adapter.execute(
            f"INSERT INTO {target_qualified} ({column_sql}) "
            f"SELECT {column_sql} FROM {source_qualified} "
            f"WHERE {quote_ident(kind, source_key)} = {ph}",
            [value],
        )
        deleted = adapter.execute(
            f"DELETE FROM {source_qualified} WHERE {quote_ident(kind, source_key)} = {ph}",
            [value],
        )
        rows = max(0, moved.row_count) or max(0, deleted.row_count)
        per_table[source_resolved] = rows
        total += rows
    return total, per_table


def _set_archive_flag(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    cfg: MeasureTableConfig,
    file_id: Any,
    value: int,
) -> None:
    """Ставит/сбрасывает флаг Archive в журнале (saunders) и метаданных (files).

    Как Transat_Archive: Update saunders set Archive='1' и
    Set_FIles_Archive_Attribute: Update files set Archive='1' where ID=File_ID.
    """
    ph = placeholder(kind)
    value_id = _normalize_file_id(file_id)
    log_table = _resolve_table(adapter, cfg.file_log, database)
    if log_table is not None:
        columns = _columns_map(adapter, log_table, database)
        file_id_col = _pick(columns, "File_ID")
        archive_col = _pick(columns, "Archive")
        if file_id_col and archive_col:
            adapter.execute(
                f"UPDATE {qualify_table(kind, log_table, database=database)} "
                f"SET {quote_ident(kind, archive_col)} = {ph} "
                f"WHERE {quote_ident(kind, file_id_col)} = {ph}",
                [value, value_id],
            )
    meta_table = _resolve_table(adapter, cfg.file_meta, database)
    if meta_table is not None:
        meta_columns = _columns_map(adapter, meta_table, database)
        meta_id = _pick(meta_columns, "ID")
        meta_archive = _pick(meta_columns, "Archive")
        if meta_id and meta_archive:
            adapter.execute(
                f"UPDATE {qualify_table(kind, meta_table, database=database)} "
                f"SET {quote_ident(kind, meta_archive)} = {ph} "
                f"WHERE {quote_ident(kind, meta_id)} = {ph}",
                [value, value_id],
            )


def _run_move(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    direction: str,
    params: FileArchiveParams,
    dry_run: bool = False,
    user: str = "anonymous",
    connection_id: int | None = None,
) -> FileArchiveResult:
    """Прогон перемещения файлов: отбор, перенос строк, флаги, журналирование."""
    started = monotonic()
    if direction not in ("archive", "restore"):
        raise AppError(
            code="invalid_archive_direction",
            message=f"Неизвестное направление перемещения: {direction!r}",
            http_status=400,
        )
    if getattr(adapter.config, "read_only", False) and not dry_run:
        raise ReadOnlyViolationError()

    candidates, _machines, cutoff_text = _collect_candidates(
        adapter,
        kind=kind,
        database=database,
        direction=direction,
        params=params,
    )
    result = FileArchiveResult(
        direction=direction,
        dry_run=dry_run,
        candidates=candidates,
        older_than_months=params.older_than_months,
        keep_last=params.keep_last,
        cutoff=cutoff_text,
    )
    if dry_run:
        result.duration_ms = int((monotonic() - started) * 1000)
        return result

    cfg = _table_config(params.tables)
    for candidate in candidates:
        outcome = FileMoveOutcome(
            file_id=candidate.file_id,
            filename=candidate.filename,
            machine_name=candidate.machine_name,
            machine_type=candidate.machine_type,
        )
        try:
            type_key = _fold_type(candidate.machine_type)
            if type_key not in TYPE_DATA_TABLES:
                raise AppError(
                    code="file_archive_type_unknown",
                    message=(
                        f"Тип установки '{candidate.machine_type}' не входит в известные "
                        f"({', '.join(sorted(set(TYPE_DATA_TABLES)))}); строки данных "
                        "не переносятся, возможен только флаг Archive"
                    ),
                    http_status=400,
                )
            adapter.begin()
            try:
                rows, per_table = _move_file_rows(
                    adapter,
                    kind=kind,
                    database=database,
                    type_key=type_key,
                    file_id=candidate.file_id,
                    direction=direction,
                    auto_create=params.auto_create,
                )
                _set_archive_flag(
                    adapter,
                    kind=kind,
                    database=database,
                    cfg=cfg,
                    file_id=candidate.file_id,
                    value=1 if direction == "archive" else 0,
                )
                adapter.commit()
            except Exception:
                adapter.rollback()
                raise
            outcome.moved = True
            outcome.rows = rows
            outcome.tables = per_table
            result.moved += 1
            result.rows += rows
        except Exception as exc:  # noqa: BLE001 - ошибка одного файла не прерывает прогон
            outcome.moved = False
            outcome.error = str(exc)
            result.failed += 1
            log_error(
                user=user,
                connection_id=connection_id,
                source=f"file_archive.{'archive' if direction == 'archive' else 'restore'}",
                message=f"Файл {candidate.filename} (File_ID {candidate.file_id}): {exc}",
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={
                    "file_id": candidate.file_id,
                    "filename": candidate.filename,
                    "machine": candidate.machine_name,
                    "direction": direction,
                },
            )
            if params.stop_on_error:
                break
        result.outcomes.append(outcome)

    result.duration_ms = int((monotonic() - started) * 1000)
    log_operation(
        user=user,
        connection_id=connection_id,
        action=f"file_archive_{direction}",
        object_name=cfg.file_log,
        details={
            "direction": direction,
            "older_than_months": params.older_than_months,
            "keep_last": params.keep_last,
            "cutoff": cutoff_text,
            "machine_name": params.machine_name,
            "machine_type": params.machine_type,
            "file_ids": [str(i) for i in params.file_ids] if params.file_ids else None,
            "candidates": len(result.candidates),
            "moved": result.moved,
            "failed": result.failed,
            "rows": result.rows,
            "stop_on_error": params.stop_on_error,
        },
        rows_affected=result.rows,
        duration_ms=result.duration_ms,
        status="error" if result.failed else "ok",
    )
    return result


# ---------- Публичные функции ----------


def preview_file_archive(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    direction: str = "archive",
    params: FileArchiveParams | None = None,
) -> dict[str, Any]:
    """Список файлов, попадающих под параметры перемещения (без изменений)."""
    result = _run_move(
        adapter,
        kind=kind,
        database=database,
        direction=direction,
        params=params or FileArchiveParams(),
        dry_run=True,
    )
    return result.as_dict()


def archive_files(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    params: FileArchiveParams | None = None,
    dry_run: bool = False,
    user: str = "anonymous",
    connection_id: int | None = None,
) -> dict[str, Any]:
    """Отправляет файлы установок в архив (dry_run - только отчет)."""
    return _run_move(
        adapter,
        kind=kind,
        database=database,
        direction="archive",
        params=params or FileArchiveParams(),
        dry_run=dry_run,
        user=user,
        connection_id=connection_id,
    ).as_dict()


def restore_files(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None = None,
    params: FileArchiveParams | None = None,
    dry_run: bool = False,
    user: str = "anonymous",
    connection_id: int | None = None,
) -> dict[str, Any]:
    """Возвращает архивные файлы в основную таблицу (dry_run - только отчет)."""
    return _run_move(
        adapter,
        kind=kind,
        database=database,
        direction="restore",
        params=params or FileArchiveParams(),
        dry_run=dry_run,
        user=user,
        connection_id=connection_id,
    ).as_dict()


def run_file_archive_job(
    payload: dict[str, Any],
    pool_manager: Any,
    *,
    connection_id: int | None = None,
    db_path: Any = None,
    user: str = "scheduler",
) -> dict[str, Any]:
    """Выполнение задания планировщика типа file_archive.

    Подключение берется из задания (job.connection_id), параметры отбора -
    из payload (валидация совпадает с jobs.validate_job_payload). Запускает
    архивацию и возвращает сводку для job_runs. Ошибки отдельных файлов
    пишутся в error_log внутри archive_files (Rocket.Chat - category
    ``file_archive``); сбой подключения/параметров фиксируется здесь.
    """
    from app.services.connections import get_connection_config
    from app.services.metrics import measure_access

    resolved = connection_id if connection_id is not None else payload.get("connection_id")
    if isinstance(resolved, bool) or not isinstance(resolved, int) or resolved <= 0:
        raise AppError(
            code="invalid_job_payload",
            message="Для задания file_archive укажите connection_id",
            http_status=400,
        )
    params = FileArchiveParams(
        older_than_months=int(payload.get("older_than_months") or 0),
        keep_last=int(payload.get("keep_last") or 0),
        machine_name=str(payload.get("machine_name") or ""),
        machine_type=str(payload.get("machine_type") or ""),
        tables=payload.get("tables") or None,
        auto_create=bool(payload.get("auto_create", False)),
        stop_on_error=bool(payload.get("stop_on_error", False)),
    )
    config = get_connection_config(connection_id, db_path=db_path)
    with measure_access(connection_id, "file_archive_job"):
        with pool_manager.checkout(connection_id, config) as db:
            result = archive_files(
                db,
                kind=config.kind,
                database=payload.get("database"),
                params=params,
                user=user,
                connection_id=connection_id,
            )
    moved = int(result["moved"])
    failed = int(result["failed"])
    rows = int(result["rows"])
    message = (
        f"Архивация: отправлено {moved}, ошибок {failed}, строк данных {rows}"
        if moved or failed
        else "Архивация: нет файлов, попадающих под параметры"
    )
    return {
        "kind": "file_archive",
        "status": "error" if failed else "ok",
        "moved": moved,
        "failed": failed,
        "rows": rows,
        "candidates": len(result["candidates"]),
        "duration_ms": int(result["duration_ms"]),
        "message": message,
    }


__all__ = [
    "ArchiveCandidate",
    "FileArchiveParams",
    "FileArchiveResult",
    "FileMoveOutcome",
    "MAX_KEEP_LAST",
    "MAX_OLDER_THAN_MONTHS",
    "archive_files",
    "preview_file_archive",
    "restore_files",
    "run_file_archive_job",
]
