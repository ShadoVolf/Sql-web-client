"""Контроль прав ролей при выполнении SQL-запросов и сценариев (P3.4)."""

from __future__ import annotations

import re
from typing import Literal

from fastapi import Request

from app.core.errors import AppError
from app.db.service_db import service_db_session
from app.services.queries import (
    first_sql_keyword,
    split_script_statements,
    strip_leading_sql_comments,
)

RoleName = Literal["viewer", "editor", "admin"]
SqlLevel = Literal["read", "dml", "ddl"]

_VALID_ROLES = {"viewer", "editor", "admin"}
_READ_KEYWORDS = {"SELECT", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "VALUES"}
_DML_KEYWORDS = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "MERGE",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "START",
    "SAVEPOINT",
}
_DDL_KEYWORDS = {
    "CREATE",
    "ALTER",
    "DROP",
    "TRUNCATE",
    "RENAME",
    "GRANT",
    "REVOKE",
    "ATTACH",
    "DETACH",
    "VACUUM",
    "REINDEX",
    "COMMENT",
}


def _strip_literals_and_comments(sql: str) -> str:
    """Заменяет строковые литералы и комментарии на пробелы для безопасного анализа."""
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


def _main_verb_after_with(cleaned: str) -> str:
    """Находит основной глагол после CTE-блоков WITH (...), (...)."""
    depth = 0
    i = 0
    n = len(cleaned)
    seen_paren = False
    while i < n:
        ch = cleaned[i]
        if ch == "(":
            depth += 1
            seen_paren = True
        elif ch == ")":
            depth = max(0, depth - 1)
            if seen_paren and depth == 0:
                rest = cleaned[i + 1 :].lstrip()
                if rest.startswith(","):
                    i += 1
                    continue
                match = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)", rest)
                if match:
                    return match.group(1).upper()
        i += 1
    return "SELECT"


def classify_sql_access(sql: str) -> SqlLevel:
    """Определяет уровень доступа оператора: read, dml или ddl."""
    cleaned = _strip_literals_and_comments(strip_leading_sql_comments(sql)).strip()
    head = first_sql_keyword(cleaned)
    if not head:
        return "read"

    if head == "WITH":
        head = _main_verb_after_with(cleaned)

    if head == "PRAGMA":
        return "ddl" if "=" in cleaned else "read"

    if head in _READ_KEYWORDS:
        if head == "SELECT" and re.search(r"\bINTO\b", cleaned, flags=re.IGNORECASE):
            return "ddl"
        return "read"

    if head in _DML_KEYWORDS:
        return "dml"

    if head in _DDL_KEYWORDS:
        return "ddl"

    return "ddl"


def resolve_request_role(request: Request) -> RoleName:
    """Определяет роль пользователя из state (Этап 8), заголовка X-Role или таблицы users."""
    state_role = getattr(request.state, "role", None)
    if isinstance(state_role, str) and state_role.strip():
        candidate = state_role.strip().lower()
        if candidate in _VALID_ROLES:
            return candidate  # type: ignore[return-value]

    header_role = request.headers.get("X-Role", "").strip().lower()
    if header_role:
        if header_role not in _VALID_ROLES:
            raise AppError(
                code="invalid_role",
                message=f"Неизвестная роль пользователя: {header_role}",
                http_status=403,
            )
        return header_role  # type: ignore[return-value]

    header_user = request.headers.get("X-User", "").strip()
    if header_user:
        try:
            with service_db_session() as conn:
                row = conn.execute(
                    "SELECT role, disabled FROM users WHERE login = ?", (header_user,)
                ).fetchone()
            if row is not None and not row["disabled"] and row["role"] in _VALID_ROLES:
                return str(row["role"])  # type: ignore[return-value]
        except Exception:
            pass

    return "admin"


def ensure_sql_allowed(
    role: str,
    sql: str,
    *,
    allow_multiple: bool = False,
) -> None:
    """Проверяет допустимость SQL для роли: viewer (SELECT), editor (без DDL), admin (все)."""
    if role not in _VALID_ROLES:
        raise AppError(
            code="invalid_role",
            message=f"Неизвестная роль пользователя: {role}",
            http_status=403,
        )

    statements = split_script_statements(sql)
    if not statements:
        raise AppError(code="empty_sql", message="Текст SQL-запроса пуст", http_status=400)

    if not allow_multiple and len(statements) > 1:
        raise AppError(
            code="multiple_statements_not_allowed",
            message="Для выполнения нескольких операторов используйте режим сценария",
            http_status=400,
        )

    if role == "admin":
        return

    for idx, stmt in enumerate(statements, start=1):
        level = classify_sql_access(stmt)
        if role == "viewer" and level != "read":
            prefix = f"Оператор #{idx}: " if allow_multiple else ""
            raise AppError(
                code="permission_denied",
                message=f"{prefix}роль viewer разрешает только запросы чтения (SELECT)",
                http_status=403,
                details={"role": role, "statement_index": idx, "required_level": level},
            )
        if role == "editor" and level == "ddl":
            prefix = f"Оператор #{idx}: " if allow_multiple else ""
            raise AppError(
                code="permission_denied",
                message=f"{prefix}роль editor запрещает DDL-операции (CREATE, ALTER, DROP и др.)",
                http_status=403,
                details={"role": role, "statement_index": idx, "required_level": level},
            )
