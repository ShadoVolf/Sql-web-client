"""Защита при выполнении SQL: лимиты строк/времени и проверка WHERE (P3.11)."""

from __future__ import annotations

import re
from typing import Any

from app.core.config import get_settings
from app.core.errors import AppError

_NO_WHERE_TARGETS = {"UPDATE", "DELETE"}


def strip_literals_and_comments(sql: str) -> str:
    """Заменяет строковые литералы и SQL-комментарии на пробелы."""
    out: list[str] = []
    i = 0
    n = len(sql)
    in_single = False
    in_double = False
    in_line = False
    in_block = False

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        if in_line:
            if ch == "\n":
                in_line = False
                out.append("\n")
            i += 1
            continue

        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
                out.append(" ")
                i += 2
                continue
            i += 1
            continue

        if in_single:
            if ch == "'" and nxt == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
                out.append(" ")
            i += 1
            continue

        if in_double:
            if ch == '"' and nxt == '"':
                i += 2
                continue
            if ch == '"':
                in_double = False
                out.append(" ")
            i += 1
            continue

        if ch == "-" and nxt == "-":
            in_line = True
            i += 2
            continue

        if ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue

        if ch == "'":
            in_single = True
            out.append(" ")
            i += 1
            continue

        if ch == '"':
            in_double = True
            out.append(" ")
            i += 1
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _remove_parenthesized_groups(cleaned: str) -> str:
    """Удаляет содержимое круглых скобок, оставляя только верхнеуровневую структуру SQL."""
    out: list[str] = []
    depth = 0
    for ch in cleaned:
        if ch == "(":
            depth += 1
            out.append(" ")
        elif ch == ")":
            if depth > 0:
                depth -= 1
            out.append(" ")
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _leading_keyword(cleaned: str) -> str:
    match = re.match(r"^\s*([A-Za-z_][A-Za-z0-9_]*)", cleaned)
    return match.group(1).upper() if match else ""


def _effective_verb(top_level_sql: str) -> str:
    head = _leading_keyword(top_level_sql)
    if head != "WITH":
        return head
    # После удаления (...) верхний уровень CTE выглядит как WITH cte AS , cte2 AS DELETE ...
    rest = re.sub(r"^\s*WITH\b", "", top_level_sql, count=1, flags=re.IGNORECASE)
    match = re.search(
        r"\b(SELECT|INSERT|UPDATE|DELETE|MERGE|REPLACE)\b",
        rest,
        flags=re.IGNORECASE,
    )
    return match.group(1).upper() if match else "SELECT"


def get_query_limits() -> dict[str, int]:
    """Возвращает текущие лимиты безопасности SQL-режима из конфигурации."""
    settings = get_settings()
    return {
        "default_limit": settings.query_default_limit,
        "max_rows": settings.query_max_rows,
        "default_timeout_ms": settings.query_default_timeout_ms,
        "max_timeout_ms": settings.query_max_timeout_ms,
    }


def validate_query_limits(
    limit: int | None = None,
    timeout_ms: int | None = None,
) -> tuple[int, int]:
    """Проверяет и возвращает допустимые (limit, timeout_ms) согласно настройкам сервера."""
    settings = get_settings()
    effective_limit = settings.query_default_limit if limit is None else int(limit)
    effective_timeout = settings.query_default_timeout_ms if timeout_ms is None else int(timeout_ms)

    if effective_limit < 1 or effective_limit > settings.query_max_rows:
        raise AppError(
            code="max_rows_exceeded",
            message=(
                f"Лимит строк ({effective_limit}) должен быть в диапазоне "
                f"от 1 до {settings.query_max_rows}"
            ),
            http_status=400,
            details={"limit": effective_limit, "max_rows": settings.query_max_rows},
        )

    if effective_timeout < 100 or effective_timeout > settings.query_max_timeout_ms:
        raise AppError(
            code="max_timeout_exceeded",
            message=(
                f"Таймаут ({effective_timeout} мс) должен быть в диапазоне "
                f"от 100 до {settings.query_max_timeout_ms} мс"
            ),
            http_status=400,
            details={
                "timeout_ms": effective_timeout,
                "max_timeout_ms": settings.query_max_timeout_ms,
            },
        )

    return effective_limit, effective_timeout


def find_statements_without_where(statements: list[str]) -> list[dict[str, Any]]:
    """Ищет среди операторов UPDATE и DELETE без верхнеуровневого условия WHERE."""
    flagged: list[dict[str, Any]] = []
    for idx, stmt in enumerate(statements, start=1):
        cleaned = strip_literals_and_comments(stmt)
        top_level = _remove_parenthesized_groups(cleaned)
        verb = _effective_verb(top_level)
        if verb in _NO_WHERE_TARGETS and not re.search(
            r"\bWHERE\b", top_level, flags=re.IGNORECASE
        ):
            flagged.append(
                {
                    "statement_index": idx,
                    "operation": verb,
                    "sql_preview": stmt.strip()[:200],
                }
            )
    return flagged


def ensure_where_safety(statements: list[str], *, confirm_no_where: bool) -> str | None:
    """Блокирует UPDATE/DELETE без WHERE до подтверждения или возвращает предупреждение."""
    unsafe = find_statements_without_where(statements)
    if not unsafe:
        return None
    if not confirm_no_where:
        ops = ", ".join(sorted({item["operation"] for item in unsafe}))
        raise AppError(
            code="missing_where_confirmation",
            message=(
                f"Обнаружен запрос {ops} без условия WHERE. "
                "Подтвердите выполнение, чтобы изменить или удалить все строки."
            ),
            http_status=400,
            details={"requires_confirmation": True, "statements": unsafe},
        )
    return "Выполнено изменение/удаление без условия WHERE (подтверждено пользователем)"
