"""Очистка (TRUNCATE) и удаление (DROP) существующих таблиц - дополнение к
дизайнеру таблиц (задача 18: режим «Изменить существующую»).

Операции доступны на вкладке «Создание таблиц» в режиме изменения: оператор
выбирает таблицу и либо опустошает её (структура сохраняется), либо удаляет
целиком (структура и данные). Сервис:

- проверяет существование таблицы по метаданным СУБД (resolve_table);
- строит оператор под диалект выбранного подключения;
- выполняет его одной транзакцией (begin/commit/rollback адаптера);
- поддерживает dry_run - возврат оператора без выполнения.

Диалекты:

- очистка: MySQL/MSSQL - нативный TRUNCATE TABLE (мгновенно, сбрасывает
  автоинкремент); SQLite/DBF/Db2/Access - DELETE FROM (в SQLite TRUNCATE нет,
  Access его не знает, Db2 требует строгой формы TRUNCATE ... IMMEDIATE).
  Для MSSQL-таблиц, связанных внешними ключами (TRUNCATE запрещен), есть
  принудительный DELETE FROM - опция use_delete.
- удаление: DROP TABLE во всех диалектах, кроме DBF-зеркала - там удаление
  таблицы разъединяет зеркало и DBF-файлы, поэтому запрещено.

Подключения с флагом read_only отклоняются (ReadOnlyViolationError), как и в
остальных изменяющих сервисах.
"""

from __future__ import annotations

from dataclasses import dataclass
from time import monotonic

from app.core.errors import AppError
from app.db.adapters.base import (
    ConnectionAdapter,
    QueryExecutionError,
    ReadOnlyViolationError,
)
from app.services.sql_dialect import qualify_table
from app.services.tables import resolve_table
from app.services.values import humanize_query_error

# Диалекты с нативным TRUNCATE TABLE. Остальные очищаются DELETE FROM.
_TRUNCATE_KINDS = frozenset({"mysql", "mssql"})


@dataclass(slots=True)
class TruncateTableResult:
    """Итог очистки таблицы: оператор, число удаленных строк, режим."""

    table: str
    statements: list[str]
    deleted_rows: int
    used_truncate: bool
    dry_run: bool
    duration_ms: int


@dataclass(slots=True)
class DropTableResult:
    """Итог удаления таблицы: выполненный (или предпросмотренный) оператор."""

    table: str
    statements: list[str]
    dry_run: bool
    duration_ms: int


def _clean_table_name(table: str) -> str:
    clean = (table or "").strip()
    if not clean:
        raise AppError(
            code="invalid_table",
            message="Не указано имя таблицы",
            http_status=400,
        )
    return clean


def _qualified_name(
    adapter: ConnectionAdapter,
    kind: str,
    table: str,
    database: str | None,
) -> str:
    """Проверяет таблицу по метаданным и возвращает квалифицированное имя."""
    canonical_table, schema = resolve_table(adapter, table, database)
    return qualify_table(kind, canonical_table, database=database, schema=schema)


def _count_rows(adapter: ConnectionAdapter, qualified: str) -> int:
    """Число строк таблицы до очистки - для ответа и журнала операций."""
    try:
        result = adapter.select(f"SELECT COUNT(*) FROM {qualified}")
    except QueryExecutionError:
        return 0
    if not result.rows or not result.rows[0]:
        return 0
    try:
        return int(result.rows[0][0] or 0)
    except (TypeError, ValueError):
        return 0


def build_truncate_sql(kind: str, qualified: str, use_delete: bool = False) -> str:
    """Очистка таблицы под диалект: TRUNCATE TABLE или DELETE FROM."""
    if not use_delete and kind in _TRUNCATE_KINDS:
        return f"TRUNCATE TABLE {qualified};"
    return f"DELETE FROM {qualified};"


def build_drop_sql(qualified: str) -> str:
    """Удаление таблицы: DROP TABLE (единая форма для всех диалектов)."""
    return f"DROP TABLE {qualified};"


def _run_statements(
    adapter: ConnectionAdapter,
    statements: list[str],
) -> None:
    """Выполняет операторы одной транзакцией с откатом при ошибке."""
    try:
        adapter.begin()
        for statement in statements:
            adapter.execute(statement)
        adapter.commit()
    except QueryExecutionError as exc:
        adapter.rollback()
        translated = humanize_query_error(exc)
        if translated is exc:
            raise
        raise translated from exc
    except Exception:
        adapter.rollback()
        raise


def plan_truncate_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
    use_delete: bool = False,
) -> tuple[str, list[str], int, bool]:
    """Готовит очистку без выполнения.

    Возвращает (каноническое имя таблицы, операторы, число строк, будет ли
    использован нативный TRUNCATE).
    """
    clean = _clean_table_name(table)
    qualified = _qualified_name(adapter, kind, clean, database)
    used_truncate = not use_delete and kind in _TRUNCATE_KINDS
    statement = build_truncate_sql(kind, qualified, use_delete=use_delete)
    deleted_rows = _count_rows(adapter, qualified)
    return clean, [statement], deleted_rows, used_truncate


def truncate_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
    use_delete: bool = False,
    dry_run: bool = False,
) -> TruncateTableResult:
    """Опустошает таблицу: все строки удаляются, структура сохраняется."""
    if adapter.config.read_only:
        raise ReadOnlyViolationError()

    started = monotonic()
    canonical_table, statements, deleted_rows, used_truncate = plan_truncate_table(
        adapter,
        kind=kind,
        table=table,
        database=database,
        use_delete=use_delete,
    )

    if not dry_run:
        _run_statements(adapter, statements)

    duration_ms = int((monotonic() - started) * 1000)
    return TruncateTableResult(
        table=canonical_table,
        statements=statements,
        deleted_rows=deleted_rows,
        used_truncate=used_truncate,
        dry_run=dry_run,
        duration_ms=duration_ms,
    )


def plan_drop_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
) -> tuple[str, list[str]]:
    """Готовит удаление таблицы без выполнения.

    Возвращает (каноническое имя таблицы, операторы).
    """
    clean = _clean_table_name(table)
    if kind == "dbf":
        raise AppError(
            code="drop_not_supported",
            message=(
                "Удаление таблиц в DBF-зеркале не поддерживается: таблицы зеркала "
                "соответствуют DBF-файлам, DROP разорвал бы связь. Очистите таблицу "
                "(DELETE) или удалите файл в папке источника."
            ),
            http_status=400,
        )
    qualified = _qualified_name(adapter, kind, clean, database)
    return clean, [build_drop_sql(qualified)]


def drop_table(
    adapter: ConnectionAdapter,
    *,
    kind: str,
    table: str,
    database: str | None = None,
    dry_run: bool = False,
) -> DropTableResult:
    """Удаляет таблицу целиком вместе со структурой и данными."""
    if adapter.config.read_only:
        raise ReadOnlyViolationError()

    started = monotonic()
    canonical_table, statements = plan_drop_table(
        adapter,
        kind=kind,
        table=table,
        database=database,
    )

    if not dry_run:
        _run_statements(adapter, statements)

    duration_ms = int((monotonic() - started) * 1000)
    return DropTableResult(
        table=canonical_table,
        statements=statements,
        dry_run=dry_run,
        duration_ms=duration_ms,
    )


__all__ = [
    "DropTableResult",
    "TruncateTableResult",
    "build_drop_sql",
    "build_truncate_sql",
    "drop_table",
    "plan_drop_table",
    "plan_truncate_table",
    "truncate_table",
]
