"""Универсальный движок переноса выбранных строк таблиц в архивные таблицы.

По образцу Transat_Archive.FUNC_DATA.add_to_Archie: строки читаются из
основной таблицы по значению ключа, копируются в архивную таблицу
(INSERT ... SELECT) и удаляются из основной. Отличие от архива файлов
установок (services/file_archive.py): в архив уходят ТОЛЬКО выбранные
строки (row_ids) - автоматического отбора по возрасту и keep_last нет,
реестра-журнала с флагом Archive тоже нет (каждая таблица сама себе
реестр).

Особенности (безопасность и наблюдаемость, как в file_archive):

- все значения уходят параметрами, идентификаторы экранируются по
  диалекту источника (sql_dialect.quote_ident/placeholder);
- перенос одной строки - одна транзакция: сбой откатывает только её,
  остальные обрабатываются (stop_on_error прерывает прогон);
- колонка-счетчик (ID/RecordID) приемника не переносится никогда (как
  drop_str в add_to_Archie): архивная таблица назначает собственные
  значения; поэтому ключом лучше задавать естественный идентификатор
  строки (SpecID, File_ID, номер протокола) - он копируется в архив;
- таблицы пары без колонки-ключа или без строк пропускаются;
- auto_create - создать недостающую таблицу-приемник по образцу
  источника (MySQL: CREATE TABLE ... LIKE; SQLite: CREATE TABLE ... AS
  SELECT ... WHERE 0; MSSQL: SELECT ... INTO ... WHERE 0);
- операции пишутся в operation_log, ошибки - в error_log (источник
  задает сервис-обертка: spec_archive / psi_archive) с отправкой в
  Rocket.Chat (services/audit).

Движок переиспользуется двумя вкладками: «Архив спецификаций»
(таблица specification, services/spec_archive.py) и «Архив ПСИ |
Протоколы» (psidata | psidatatemp, services/psi_archive.py).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ConnectionAdapter, ReadOnlyViolationError
from app.services.audit import log_error, log_operation
from app.services.measure_files import _columns_map, _pick, _resolve_table
from app.services.sql_dialect import build_select_sql, placeholder, qualify_table, quote_ident
from app.services.tables import json_safe

logger = logging.getLogger(__name__)

# Колонки-счетчики строк (автоинкремент): при копировании не переносятся,
# если не являются ключом, - как drop_str ('ID'/'RecordID') в
# Transat_Archive.FUNC_DATA.add_to_Archie.
_ID_COLUMN_NAMES = frozenset({"id", "recordid"})

# Сколько строк показывает предпросмотр по умолчанию / максимум.
DEFAULT_PREVIEW_LIMIT = 1000
MAX_PREVIEW_LIMIT = 50_000
MAX_ROW_IDS = 10_000

# Колонки-подсказки для отображения строк в предпросмотре (в порядке
# приоритета): ключ + эти колонки дают «карточку» строки без чтения всех
# колонок широких таблиц.
_DISPLAY_HINTS: tuple[str, ...] = (
    "name",
    "filename",
    "specname",
    "protocolname",
    "title",
    "number",
    "num",
    "specnum",
    "date",
    "protocolnum",
    "type",
    "machine",
    "version",
    "status",
)
_MAX_DISPLAY_COLUMNS = 5


@dataclass(slots=True)
class RowArchivePair:
    """Пара «основная таблица -> архивная таблица»."""

    main_table: str
    archive_table: str

    def as_dict(self) -> dict[str, str]:
        return {"main": self.main_table, "archive": self.archive_table}


@dataclass(slots=True)
class RowArchiveParams:
    """Параметры переноса выбранных строк.

    row_ids - значения ключа выбранных строк (обязательны для archive и
    restore: только выбранные строки попадают в архив). key_column - имя
    колонки-ключа; пусто - автоопределение (единственный первичный ключ
    таблицы, иначе колонка ID). auto_create - создавать недостающие
    таблицы-приемники по образцу источника.
    """

    row_ids: list[Any] = field(default_factory=list)
    key_column: str = ""
    auto_create: bool = False
    stop_on_error: bool = False


@dataclass(slots=True)
class RowCandidate:
    """Строка-кандидат предпросмотра (одна строка исходной таблицы)."""

    row_id: Any
    display: dict[str, Any] = field(default_factory=dict)
    reason: str = ""


@dataclass(slots=True)
class RowMoveOutcome:
    """Итог переноса одной выбранной строки."""

    row_id: Any
    moved: bool = False
    rows: int = 0
    tables: dict[str, int] = field(default_factory=dict)
    error: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "row_id": self.row_id,
            "moved": self.moved,
            "rows": self.rows,
            "tables": self.tables,
            "error": self.error,
        }


@dataclass(slots=True)
class RowArchiveResult:
    """Сводка прогона переноса (или предпросмотра)."""

    direction: str  # 'archive' | 'restore'
    dry_run: bool = False
    tables: list[dict[str, str]] = field(default_factory=list)
    key_column: str = ""
    candidates: list[RowCandidate] = field(default_factory=list)
    outcomes: list[RowMoveOutcome] = field(default_factory=list)
    moved: int = 0
    failed: int = 0
    rows: int = 0
    duration_ms: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "direction": self.direction,
            "dry_run": self.dry_run,
            "tables": self.tables,
            "key_column": self.key_column,
            "candidates": [
                {"row_id": c.row_id, "display": c.display, "reason": c.reason}
                for c in self.candidates
            ],
            "outcomes": [o.as_dict() for o in self.outcomes],
            "moved": self.moved,
            "failed": self.failed,
            "rows": self.rows,
            "duration_ms": self.duration_ms,
        }


# ---------- Вспомогательные функции ----------


def _single_pk(adapter: ConnectionAdapter, table: str, database: str | None) -> str | None:
    """Единственная первичная колонка таблицы (иначе None)."""
    pk = [c.name for c in adapter.list_columns(table, database=database) if c.primary_key]
    return pk[0] if len(pk) == 1 else None


def _resolve_key_name(
    adapter: ConnectionAdapter,
    database: str | None,
    pairs: list[RowArchivePair],
    key_hint: str,
) -> str:
    """Имя колонки-ключа: явная подсказка или автоопределение по основной таблице.

    Автоопределение: единственный первичный ключ первой существующей
    основной таблицы, иначе колонка ID. Ключ копируется в архив всегда
    (строка должна находиться в архиве), поэтому ключом лучше задавать
    естественный идентификатор строки (SpecID, File_ID, номер протокола).
    """
    if key_hint.strip():
        wanted = key_hint.strip()
        for pair in pairs:
            resolved = _resolve_table(adapter, pair.main_table, database)
            if resolved is None:
                continue
            columns = _columns_map(adapter, resolved, database)
            canonical = _pick(columns, wanted)
            if canonical is None:
                raise AppError(
                    code="row_archive_key_missing",
                    message=(
                        f"Колонка-ключ '{wanted}' не найдена в таблице '{resolved}' "
                        "(доступные колонки: " + ", ".join(sorted(columns.values())) + ")"
                    ),
                    http_status=400,
                )
            return canonical
        raise AppError(
            code="row_archive_table_missing",
            message=(
                "Основные таблицы не найдены: "
                + ", ".join(pair.main_table for pair in pairs)
            ),
            http_status=404,
        )
    for pair in pairs:
        resolved = _resolve_table(adapter, pair.main_table, database)
        if resolved is None:
            continue
        pk = _single_pk(adapter, resolved, database)
        if pk:
            return pk
        columns = _columns_map(adapter, resolved, database)
        fallback = _pick(columns, "ID")
        if fallback:
            return fallback
        raise AppError(
            code="row_archive_key_missing",
            message=(
                f"Не удалось определить колонку-ключ таблицы '{resolved}': нет "
                "единственного первичного ключа и колонки ID; укажите key_column"
            ),
            http_status=400,
        )
    raise AppError(
        code="row_archive_table_missing",
        message="Основные таблицы не найдены: " + ", ".join(pair.main_table for pair in pairs),
        http_status=404,
    )


def _display_columns(columns: dict[str, str], key_column: str) -> list[str]:
    """Колонки-метки для карточки строки в предпросмотре (без ключа)."""
    without_key = [name for name in columns.values() if name.casefold() != key_column.casefold()]
    picked: list[str] = []
    for hint in _DISPLAY_HINTS:
        canonical = _pick(columns, hint)
        if canonical and canonical not in picked and canonical.casefold() != key_column.casefold():
            picked.append(canonical)
        if len(picked) >= _MAX_DISPLAY_COLUMNS:
            return picked
    for name in without_key:
        if name not in picked:
            picked.append(name)
        if len(picked) >= _MAX_DISPLAY_COLUMNS:
            break
    return picked


def _create_archive_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    source_table: str,
    target_table: str,
) -> None:
    """Создает таблицу-приемник по образцу источника (auto_create=True).

    MySQL: CREATE TABLE ... LIKE - точная копия структуры с ключами.
    SQLite/MSSQL: копия без ключей (SELECT ... WHERE 0) - для хранения
    архивных строк достаточно. Существующая таблица не трогается.
    """
    source_qualified = qualify_table(kind, source_table, database=database)
    target_qualified = qualify_table(kind, target_table, database=database)
    if kind == "mysql":
        sql = f"CREATE TABLE {target_qualified} LIKE {source_qualified}"
    elif kind == "mssql":
        sql = f"SELECT * INTO {target_qualified} FROM {source_qualified} WHERE 1 = 0"
    else:
        sql = f"CREATE TABLE {target_qualified} AS SELECT * FROM {source_qualified} WHERE 1 = 0"
    adapter.execute(sql)


def _pair_source_target(pair: RowArchivePair, direction: str) -> tuple[str, str]:
    """(источник, приемник) пары для направления переноса."""
    if direction == "archive":
        return pair.main_table, pair.archive_table
    return pair.archive_table, pair.main_table


def _resolve_pair(
    adapter: ConnectionAdapter,
    database: str | None,
    pair: RowArchivePair,
    direction: str,
    key_name: str,
) -> tuple[str | None, str | None, str | None]:
    """Резолвит пару для направления: (источник, ключ источника, приемник).

    Таблицы без колонки-ключа пропускаются (источник None) - они не
    относятся к переносимой строке, как таблицы без File_ID в file_archive.
    """
    source_name, target_name = _pair_source_target(pair, direction)
    source = _resolve_table(adapter, source_name, database)
    if source is None:
        return None, None, None
    source_key = _pick(_columns_map(adapter, source, database), key_name)
    if source_key is None:
        return None, None, None
    target = _resolve_table(adapter, target_name, database)
    return source, source_key, target


def _copy_columns(
    source_columns: dict[str, str],
    target_columns: dict[str, str],
    target_pk: str | None,
    key_column: str,
) -> list[str]:
    """Общие колонки пары для INSERT ... SELECT.

    Колонка-счетчик (ID/RecordID) приемника не переносится - архивная
    таблица назначает собственные значения, как drop_str в
    Transat_Archive (это же правило работает в обратную сторону при
    возврате). Если ключ совпадает со счетчиком, строка ищется в архиве
    по естественно заданному ключу либо по новому значению счетчика
    (предпросмотр показывает фактические ключи архива).
    """
    columns = [name for folded, name in source_columns.items() if folded in target_columns]
    if target_pk and target_pk.casefold() in _ID_COLUMN_NAMES:
        columns = [name for name in columns if name.casefold() != target_pk.casefold()]
    return columns


def _count_source_rows(
    adapter: ConnectionAdapter,
    kind: str,
    source: str,
    source_key: str,
    value: Any,
    database: str | None,
) -> int:
    ph = placeholder(kind)
    stmt = adapter.select(
        f"SELECT COUNT(*) FROM {qualify_table(kind, source, database=database)} "
        f"WHERE {quote_ident(kind, source_key)} = {ph}",
        [value],
    )
    return int(stmt.rows[0][0]) if stmt.rows else 0


# ---------- Предпросмотр ----------


def preview_rows(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    pairs: list[RowArchivePair],
    direction: str = "archive",
    params: RowArchiveParams | None = None,
    limit: int = DEFAULT_PREVIEW_LIMIT,
) -> dict[str, Any]:
    """Строки исходной таблицы направления (без изменений БД).

    direction='archive' - строки основной таблицы первой пары (что можно
    отправить в архив); 'restore' - строки архивной таблицы (что можно
    вернуть). Возвращает словарь RowArchiveResult.
    """
    if direction not in ("archive", "restore"):
        raise AppError(
            code="invalid_archive_direction",
            message=f"Неизвестное направление перемещения: {direction!r}",
            http_status=400,
        )
    params = params or RowArchiveParams()
    started = monotonic()
    key_name = _resolve_key_name(adapter, database, pairs, params.key_column)

    source_name, _target = _pair_source_target(pairs[0], direction)
    source = _resolve_table(adapter, source_name, database)
    if source is None:
        if direction == "restore":
            # Архивной таблицы еще нет - архив пуст, candidates пустые
            result = RowArchiveResult(
                direction=direction,
                tables=[pair.as_dict() for pair in pairs],
                key_column=key_name,
                candidates=[],
                duration_ms=int((monotonic() - started) * 1000),
            )
            return result.as_dict()
        raise AppError(
            code="row_archive_table_missing",
            message=f"Таблица '{source_name}' не найдена в базе",
            http_status=404,
        )
    source_key = _pick(_columns_map(adapter, source, database), key_name)
    if source_key is None:
        raise AppError(
            code="row_archive_key_missing",
            message=f"В таблице '{source}' нет колонки-ключа '{key_name}'",
            http_status=400,
        )
    columns = _columns_map(adapter, source, database)
    display = _display_columns(columns, source_key)
    select_columns = [source_key] + [name for name in display if name != source_key]
    qualified = qualify_table(kind, source, database=database)
    stmt = build_select_sql(
        kind,
        qualified,
        select_columns,
        [],
        [],
        [(source_key, "asc")],
        limit=max(1, min(int(limit), MAX_PREVIEW_LIMIT)),
        offset=0,
    )
    result_set = adapter.select(stmt.sql, stmt.params)
    names = [str(n).casefold() for n in (result_set.columns or select_columns)]

    def cell(row: tuple, wanted: str) -> Any:
        pos = names.index(wanted.casefold()) if wanted.casefold() in names else None
        return row[pos] if pos is not None and pos < len(row) else None

    candidates: list[RowCandidate] = []
    for row in result_set.rows:
        row_id = cell(row, source_key)
        card: dict[str, Any] = {}
        for name in display:
            value = json_safe(cell(row, name))
            text = "" if value is None else str(value)
            card[name] = text[:120]
        candidates.append(RowCandidate(row_id=row_id, display=card))
    result = RowArchiveResult(
        direction=direction,
        tables=[pair.as_dict() for pair in pairs],
        key_column=key_name,
        candidates=candidates,
        duration_ms=int((monotonic() - started) * 1000),
    )
    return result.as_dict()


# ---------- Перенос ----------


def _move_row(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    pairs: list[RowArchivePair],
    direction: str,
    key_name: str,
    value: Any,
    auto_create: bool,
) -> tuple[int, dict[str, int]]:
    """Переносит строки одного значения ключа между таблицами пар.

    direction='archive' - INSERT INTO <архив> SELECT ... FROM <основная>,
    затем DELETE FROM <основная>; 'restore' - обратное направление.
    Возвращает (число строк, словарь «таблица -> строк»). Вызывается
    внутри транзакции.
    """
    ph = placeholder(kind)
    total = 0
    per_table: dict[str, int] = {}
    seen_pairs: set[tuple[str, str]] = set()
    for pair in pairs:
        source, source_key, target = _resolve_pair(adapter, database, pair, direction, key_name)
        if source is None or source_key is None:
            continue  # таблицы нет или нет колонки-ключа - строк там быть не может
        target_name = _pair_source_target(pair, direction)[1]
        pair_key = (source.casefold(), (target or target_name).casefold())
        if pair_key in seen_pairs:
            continue
        source_rows = _count_source_rows(adapter, kind, source, source_key, value, database)
        if source_rows == 0:
            continue  # строк с ключом в источнике нет - пара не участвует
        if target is None:
            if not auto_create:
                raise AppError(
                    code="row_archive_table_missing",
                    message=(
                        f"Таблица-приемник '{target_name}' не найдена "
                        f"(строк к переносу из '{source}': {source_rows}); "
                        "создайте её или включите auto_create"
                    ),
                    http_status=400,
                )
            _create_archive_table(
                adapter,
                kind=kind,
                database=database,
                source_table=source,
                target_table=target_name,
            )
            target = _resolve_table(adapter, target_name, database)
            if target is None:
                raise AppError(
                    code="row_archive_table_missing",
                    message=f"Не удалось создать таблицу-приемник '{target_name}'",
                    http_status=500,
                )
        target_columns = _columns_map(adapter, target, database)
        if _pick(target_columns, key_name) is None:
            # Приемник без колонки-ключа не сможет хранить строку найдемо
            raise AppError(
                code="row_archive_key_missing",
                message=(
                    f"Таблица-приемник '{target}' не имеет колонки-ключа '{key_name}' - "
                    "перенесенные строки будет невозможно найти и вернуть"
                ),
                http_status=400,
            )
        target_pk = _single_pk(adapter, target, database)
        columns = _copy_columns(
            _columns_map(adapter, source, database),
            target_columns,
            target_pk,
            key_name,
        )
        if not columns:
            raise AppError(
                code="row_archive_no_common_columns",
                message=f"У таблиц '{source}' и '{target}' нет общих колонок",
                http_status=400,
            )
        seen_pairs.add(pair_key)
        column_sql = ", ".join(quote_ident(kind, name) for name in columns)
        source_qualified = qualify_table(kind, source, database=database)
        target_qualified = qualify_table(kind, target, database=database)
        inserted = adapter.execute(
            f"INSERT INTO {target_qualified} ({column_sql}) "
            f"SELECT {column_sql} FROM {source_qualified} "
            f"WHERE {quote_ident(kind, source_key)} = {ph}",
            [value],
        )
        deleted = adapter.execute(
            f"DELETE FROM {source_qualified} WHERE {quote_ident(kind, source_key)} = {ph}",
            [value],
        )
        rows = max(0, inserted.row_count) or max(0, deleted.row_count)
        per_table[source] = rows
        total += rows
    return total, per_table


def _run_move(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    pairs: list[RowArchivePair],
    direction: str,
    params: RowArchiveParams,
    dry_run: bool = False,
    user: str = "anonymous",
    connection_id: int | None = None,
    log_source: str = "row_archive",
    log_action: str = "row_archive",
) -> RowArchiveResult:
    """Прогон переноса выбранных строк: перенос, журналирование."""
    started = monotonic()
    if direction not in ("archive", "restore"):
        raise AppError(
            code="invalid_archive_direction",
            message=f"Неизвестное направление перемещения: {direction!r}",
            http_status=400,
        )
    if not params.row_ids:
        raise AppError(
            code="row_archive_rows_required",
            message="Не выбрано ни одной строки: в архив уходят только выбранные строки (row_ids)",
            http_status=400,
        )
    if getattr(adapter.config, "read_only", False) and not dry_run:
        raise ReadOnlyViolationError()

    key_name = _resolve_key_name(adapter, database, pairs, params.key_column)
    result = RowArchiveResult(
        direction=direction,
        dry_run=dry_run,
        tables=[pair.as_dict() for pair in pairs],
        key_column=key_name,
    )
    # Дедупликация ключей с сохранением порядка (повторы ничего не меняют)
    unique_ids: list[Any] = []
    seen: set[str] = set()
    for value in params.row_ids:
        marker = str(value)
        if marker not in seen:
            seen.add(marker)
            unique_ids.append(value)

    for value in unique_ids:
        outcome = RowMoveOutcome(row_id=value)
        try:
            if dry_run:
                # Пробный прогон: считаем строки в источниках без изменений
                total = 0
                per_table: dict[str, int] = {}
                for pair in pairs:
                    source, source_key, _target = _resolve_pair(
                        adapter, database, pair, direction, key_name
                    )
                    if source is None or source_key is None:
                        continue
                    count = _count_source_rows(adapter, kind, source, source_key, value, database)
                    if count:
                        per_table[source] = count
                        total += count
                outcome.rows = total
                outcome.tables = per_table
                if total == 0:
                    outcome.error = "Строки с таким ключом не найдены в таблицах направления"
                    result.failed += 1
            else:
                adapter.begin()
                try:
                    rows, per_table = _move_row(
                        adapter,
                        kind=kind,
                        database=database,
                        pairs=pairs,
                        direction=direction,
                        key_name=key_name,
                        value=value,
                        auto_create=params.auto_create,
                    )
                    adapter.commit()
                except Exception:
                    adapter.rollback()
                    raise
                if rows == 0 and not per_table:
                    outcome.error = "Строки с таким ключом не найдены в таблицах направления"
                    result.failed += 1
                else:
                    outcome.moved = True
                    outcome.rows = rows
                    outcome.tables = per_table
                    result.moved += 1
                    result.rows += rows
        except Exception as exc:  # noqa: BLE001 - ошибка одной строки не прерывает прогон
            outcome.moved = False
            outcome.error = str(exc)
            result.failed += 1
            log_error(
                user=user,
                connection_id=connection_id,
                source=f"{log_source}.{'archive' if direction == 'archive' else 'restore'}",
                message=f"Строка {key_name}={value}: {exc}",
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"row_id": value, "key_column": key_name, "direction": direction},
            )
            if params.stop_on_error:
                result.outcomes.append(outcome)
                break
        result.outcomes.append(outcome)

    result.duration_ms = int((monotonic() - started) * 1000)
    log_operation(
        user=user,
        connection_id=connection_id,
        action=f"{log_action}_{direction}",
        object_name=pairs[0].main_table,
        details={
            "direction": direction,
            "tables": result.tables,
            "key_column": key_name,
            "row_ids": [str(v) for v in unique_ids],
            "dry_run": dry_run,
            "auto_create": params.auto_create,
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


def run_row_archive(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    database: str | None,
    pairs: list[RowArchivePair],
    direction: str,
    params: RowArchiveParams | None = None,
    dry_run: bool = False,
    user: str = "anonymous",
    connection_id: int | None = None,
    log_source: str = "row_archive",
    log_action: str = "row_archive",
) -> dict[str, Any]:
    """Переносит выбранные строки в направлении direction (dry_run - отчет)."""
    return _run_move(
        adapter,
        kind=kind,
        database=database,
        pairs=pairs,
        direction=direction,
        params=params or RowArchiveParams(),
        dry_run=dry_run,
        user=user,
        connection_id=connection_id,
        log_source=log_source,
        log_action=log_action,
    ).as_dict()


__all__ = [
    "DEFAULT_PREVIEW_LIMIT",
    "MAX_PREVIEW_LIMIT",
    "MAX_ROW_IDS",
    "RowArchivePair",
    "RowArchiveParams",
    "RowArchiveResult",
    "RowCandidate",
    "RowMoveOutcome",
    "preview_rows",
    "run_row_archive",
]
