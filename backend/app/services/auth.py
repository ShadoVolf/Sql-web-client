"""Сервис авторизации: refresh-сессии в служебной БД и журнал входов (P8.1, P8.7).

Access-токен проверяется только подписью, refresh-токен хранится отзываемым:
в auth_sessions лежит SHA-256 хэш токена, выход и смена пароля отзываются.
Все события входа-выхода пишутся в login_log (кто, когда, с какого адреса).
"""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Any

from app.core.auth import (
    ROLE_RANK,
    create_access_token,
    create_refresh_token,
    decode_refresh_token,
    verify_password,
)
from app.core.errors import AppError
from app.db.service_db import service_db_session
from app.services.users import UserRecord, get_user_by_login

logger = logging.getLogger(__name__)

LOGIN_EVENTS = ("login", "logout", "refresh", "login_failed")


def _hash_refresh_token(token: str) -> str:
    """Хэш refresh-токена: сам токен в БД не хранится."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def log_login_event(
    *,
    user: str | None,
    event: str,
    ip: str | None = None,
    user_agent: str | None = None,
    details: dict[str, Any] | str | None = None,
    db_path: Path | None = None,
) -> None:
    """Пишет событие входа/выхода в login_log (P8.7)."""
    if event not in LOGIN_EVENTS:
        raise ValueError(f"Недопустимое событие журнала входов: {event}")
    details_text = json.dumps(details, ensure_ascii=False) if isinstance(details, dict) else details
    try:
        with service_db_session(db_path) as conn:
            conn.execute(
                "INSERT INTO login_log (user, event, ip, user_agent, details) VALUES (?, ?, ?, ?, ?)",
                (user or "anonymous", event, ip, user_agent, details_text),
            )
    except Exception:
        logger.warning(
            "Не удалось записать событие в login_log (event=%s, user=%s)",
            event,
            user,
            exc_info=True,
        )


def _cleanup_expired_sessions(conn: Any) -> None:
    """Удаляет истекшие сессии: таблица не растет бесконечно."""
    conn.execute("DELETE FROM auth_sessions WHERE expires_at < datetime('now')")


def _insert_session(conn: Any, user_id: int, jti: str, expires_at: Any) -> None:
    conn.execute(
        "INSERT INTO auth_sessions (user_id, refresh_hash, expires_at) VALUES (?, ?, ?)",
        (user_id, _hash_refresh_token(jti), expires_at.strftime("%Y-%m-%d %H:%M:%S")),
    )


def _issue_pair(user: UserRecord, conn: Any) -> dict[str, Any]:
    """Создает пару токенов и регистрирует refresh-сессию."""
    access, _ = create_access_token(user.login, user.role, user.id)
    refresh, jti, expires_at = create_refresh_token(user.login, user.role, user.id)
    _insert_session(conn, user.id, jti, expires_at)
    from app.core.config import get_settings

    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "bearer",
        "expires_in": int(get_settings().access_token_minutes * 60),
        "user": {"id": user.id, "login": user.login, "role": user.role},
    }


def login(
    login_name: str,
    password: str,
    *,
    ip: str | None = None,
    user_agent: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Проверяет логин и пароль, выдает пару JWT-токенов (P8.1)."""
    record = get_user_by_login(login_name, db_path)
    invalid = AppError(
        code="invalid_credentials",
        message="Неверный логин или пароль",
        http_status=401,
    )
    if record is None:
        # Проверка хэша все равно выполняется, чтобы не выдавать время ответа
        verify_password(password, "$2b$12$C6UzMDM.H6dfI/f/IKcEeO7ZBlbXpVIWfiL2Sc1V4WeU/qZK4yZTC")
        log_login_event(
            user=login_name,
            event="login_failed",
            ip=ip,
            user_agent=user_agent,
            details={"reason": "unknown_user"},
        )
        raise invalid
    user, password_hash = record
    if user.disabled:
        log_login_event(
            user=user.login,
            event="login_failed",
            ip=ip,
            user_agent=user_agent,
            details={"reason": "disabled"},
        )
        raise AppError(
            code="user_disabled",
            message="Учетная запись отключена администратором",
            http_status=403,
        )
    if not verify_password(password, password_hash):
        log_login_event(
            user=user.login,
            event="login_failed",
            ip=ip,
            user_agent=user_agent,
            details={"reason": "bad_password"},
        )
        raise invalid

    with service_db_session(db_path) as conn:
        _cleanup_expired_sessions(conn)
        pair = _issue_pair(user, conn)
    log_login_event(user=user.login, event="login", ip=ip, user_agent=user_agent)
    return pair


def refresh_tokens(
    refresh_token: str,
    *,
    ip: str | None = None,
    user_agent: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Обновляет пару токенов: старый refresh отзывается (ротация, P8.1)."""
    payload = decode_refresh_token(refresh_token)  # 401 при истекшем/битом токене
    jti = str(payload.get("jti", ""))
    refresh_hash = _hash_refresh_token(jti)
    with service_db_session(db_path) as conn:
        row = conn.execute(
            "SELECT s.id, s.revoked_at, u.login, u.role, u.disabled, u.id AS uid "
            "FROM auth_sessions s JOIN users u ON u.id = s.user_id "
            "WHERE s.refresh_hash = ?",
            (refresh_hash,),
        ).fetchone()
        if row is None or row["revoked_at"] is not None or row["disabled"]:
            raise AppError(
                code="invalid_token", message="Сессия отозвана, войдите заново", http_status=401
            )
        user = UserRecord(
            id=int(row["uid"]),
            login=str(row["login"]),
            role=str(row["role"]),
            disabled=False,
            created_at="",
        )
        conn.execute(
            "UPDATE auth_sessions SET revoked_at = datetime('now') WHERE id = ?",
            (int(row["id"]),),
        )
        _cleanup_expired_sessions(conn)
        pair = _issue_pair(user, conn)
    log_login_event(user=user.login, event="refresh", ip=ip, user_agent=user_agent)
    return pair


def revoke_session(
    refresh_token: str,
    *,
    user: str | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
    db_path: Path | None = None,
) -> bool:
    """Отзывает refresh-сессию (выход, P8.1); возвращает True, если отозвана."""
    try:
        payload = decode_refresh_token(refresh_token)
    except AppError:
        return False  # истекший или битый токен и так недействителен
    refresh_hash = _hash_refresh_token(str(payload.get("jti", "")))
    with service_db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE auth_sessions SET revoked_at = datetime('now') "
            "WHERE refresh_hash = ? AND revoked_at IS NULL",
            (refresh_hash,),
        )
        revoked = cur.rowcount > 0
    if revoked:
        login_name = user or str(payload.get("sub", "anonymous"))
        log_login_event(user=login_name, event="logout", ip=ip, user_agent=user_agent)
    return revoked


def revoke_user_sessions(user_id: int, db_path: Path | None = None) -> int:
    """Отзывает все refresh-сессии пользователя (смена пароля, блокировка)."""
    with service_db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE auth_sessions SET revoked_at = datetime('now') "
            "WHERE user_id = ? AND revoked_at IS NULL",
            (user_id,),
        )
        return int(cur.rowcount)


def change_password(
    user_id: int,
    old_password: str,
    new_password: str,
    db_path: Path | None = None,
) -> None:
    """Смена собственного пароля: старый проверяется, сессии отзываются."""
    from app.db.service_db import service_db_session as _session
    from app.services.users import _validate_password

    _validate_password(new_password)
    with _session(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise AppError(code="user_not_found", message="Пользователь не найден", http_status=404)
    if not verify_password(old_password, str(row["password_hash"])):
        raise AppError(
            code="invalid_credentials", message="Текущий пароль указан неверно", http_status=400
        )
    from app.core.auth import hash_password

    with _session(db_path) as conn:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(new_password), user_id),
        )
    revoke_user_sessions(user_id, db_path=db_path)


def list_login_log(
    *,
    user: str | None = None,
    event: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
    offset: int = 0,
    db_path: Path | None = None,
) -> list[dict[str, Any]]:
    """Записи журнала входов с фильтрами (P8.7)."""
    clauses: list[str] = []
    params: list[Any] = []
    if user:
        clauses.append("user = ?")
        params.append(user)
    if event:
        clauses.append("event = ?")
        params.append(event)
    if date_from:
        clauses.append("ts >= ?")
        params.append(f"{date_from} 00:00:00")
    if date_to:
        clauses.append("ts < ?")
        params.append(f"{date_to} 23:59:59.999999")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    safe_limit = max(1, min(limit, 1000))
    safe_offset = max(0, offset)
    params.extend((safe_limit, safe_offset))
    with service_db_session(db_path) as conn:
        rows = conn.execute(
            "SELECT id, ts, user, event, ip, user_agent, details "
            f"FROM login_log {where_sql} "
            "ORDER BY id DESC LIMIT ? OFFSET ?",
            params,
        ).fetchall()
    return [dict(row) for row in rows]


def count_login_log(
    *,
    user: str | None = None,
    event: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    db_path: Path | None = None,
) -> int:
    """Число записей журнала входов по фильтрам (для пагинации UI)."""
    clauses: list[str] = []
    params: list[Any] = []
    if user:
        clauses.append("user = ?")
        params.append(user)
    if event:
        clauses.append("event = ?")
        params.append(event)
    if date_from:
        clauses.append("ts >= ?")
        params.append(f"{date_from} 00:00:00")
    if date_to:
        clauses.append("ts < ?")
        params.append(f"{date_to} 23:59:59.999999")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with service_db_session(db_path) as conn:
        row = conn.execute(f"SELECT COUNT(*) AS cnt FROM login_log {where_sql}", params).fetchone()
    assert row is not None
    return int(row["cnt"])


def clear_login_log(
    *,
    before: str | None = None,
    db_path: Path | None = None,
) -> int:
    """Очищает журнал входов; before='YYYY-MM-DD' - только записи старше даты (Этап 12)."""
    clauses: list[str] = []
    params: list[Any] = []
    if before:
        clauses.append("ts < ?")
        params.append(f"{before} 00:00:00")
    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with service_db_session(db_path) as conn:
        cur = conn.execute(f"DELETE FROM login_log {where_sql}", params)
        return int(cur.rowcount)


def role_rank(role: str) -> int:
    """Старшинство роли для сравнения (P8.2); неизвестная роль - ниже viewer."""
    return ROLE_RANK.get(role, -1)
