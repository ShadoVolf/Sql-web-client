"""Репозиторий пользователей служебной БД: учетные записи и роли (P8.1, P8.2).

Хэши паролей bcrypt (core/auth.py); наружу отдаются записи UserRecord без хэша.
При пустой таблице users при старте сервера создается администратор admin со
стандартным паролем (bootstrap, P8.1) - пароль нужно сменить при первом входе.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from app.core.auth import VALID_ROLES, hash_password
from app.core.config import get_settings
from app.core.errors import AppError
from app.db.service_db import service_db_session

logger = logging.getLogger(__name__)

MIN_PASSWORD_LENGTH = 4
BOOTSTRAP_ADMIN_LOGIN = "admin"


@dataclass(slots=True)
class UserRecord:
    """Публичное представление пользователя без хэша пароля."""

    id: int
    login: str
    role: str
    disabled: bool
    created_at: str


def _row_to_user(row: sqlite3.Row) -> UserRecord:
    return UserRecord(
        id=int(row["id"]),
        login=str(row["login"]),
        role=str(row["role"]),
        disabled=bool(row["disabled"]),
        created_at=str(row["created_at"]),
    )


def _validate_role(role: str) -> str:
    normalized = role.strip().lower()
    if normalized not in VALID_ROLES:
        raise AppError(
            code="invalid_role",
            message=f"Роль должна быть одной из: {', '.join(VALID_ROLES)}",
            http_status=400,
        )
    return normalized


def _validate_login(login: str) -> str:
    clean = login.strip()
    if not clean or len(clean) > 100:
        raise AppError(
            code="invalid_login",
            message="Логин обязателен и не длиннее 100 символов",
            http_status=400,
        )
    return clean


def _validate_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise AppError(
            code="weak_password",
            message=f"Пароль должен быть не короче {MIN_PASSWORD_LENGTH} символов",
            http_status=400,
        )
    return password


def get_user_by_login(login: str, db_path: Path | None = None) -> tuple[UserRecord, str] | None:
    """Возвращает пользователя вместе с хэшем пароля (только для проверки входа)."""
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE login = ?", (login.strip(),)).fetchone()
    if row is None:
        return None
    return _row_to_user(row), str(row["password_hash"])


def get_user_by_id(user_id: int, db_path: Path | None = None) -> UserRecord:
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        raise AppError(
            code="user_not_found", message=f"Пользователь id={user_id} не найден", http_status=404
        )
    return _row_to_user(row)


def list_users(db_path: Path | None = None) -> list[UserRecord]:
    with service_db_session(db_path) as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id").fetchall()
    return [_row_to_user(row) for row in rows]


def count_users(db_path: Path | None = None) -> int:
    with service_db_session(db_path) as conn:
        row = conn.execute("SELECT COUNT(*) AS cnt FROM users").fetchone()
    assert row is not None
    return int(row["cnt"])


def create_user(
    login: str,
    password: str,
    role: str = "viewer",
    db_path: Path | None = None,
) -> UserRecord:
    """Создает пользователя с bcrypt-хэшем пароля."""
    clean_login = _validate_login(login)
    _validate_password(password)
    normalized_role = _validate_role(role)
    try:
        with service_db_session(db_path) as conn:
            cur = conn.execute(
                "INSERT INTO users (login, password_hash, role) VALUES (?, ?, ?)",
                (clean_login, hash_password(password), normalized_role),
            )
            user_id = cur.lastrowid
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    except sqlite3.IntegrityError as exc:
        raise AppError(
            code="duplicate_user",
            message=f"Пользователь с логином '{clean_login}' уже существует",
            http_status=409,
        ) from exc
    assert row is not None
    return _row_to_user(row)


def update_user(
    user_id: int,
    *,
    role: str | None = None,
    disabled: bool | None = None,
    password: str | None = None,
    db_path: Path | None = None,
) -> UserRecord:
    """Обновляет роль, блокировку или пароль пользователя.

    Смена пароля или блокировка отзывают все refresh-сессии пользователя
    (services/auth.revoke_user_sessions).
    """
    normalized_role = _validate_role(role) if role is not None else None
    if password is not None:
        _validate_password(password)
    from app.services.auth import revoke_user_sessions  # локальный импорт: цикл модулей

    with service_db_session(db_path) as conn:
        existing = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if existing is None:
            raise AppError(
                code="user_not_found",
                message=f"Пользователь id={user_id} не найден",
                http_status=404,
            )

        # Последний активный администратор не может потерять роль или быть отключен
        will_be_active_admin = (normalized_role or str(existing["role"])) == "admin" and not (
            disabled if disabled is not None else bool(existing["disabled"])
        )
        if not will_be_active_admin:
            active_admins = conn.execute(
                "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND disabled = 0 AND id != ?",
                (user_id,),
            ).fetchone()
            assert active_admins is not None
            if int(active_admins["cnt"]) == 0:
                raise AppError(
                    code="last_admin",
                    message="Нельзя отключить или разжаловать последнего активного администратора",
                    http_status=409,
                )

        new_hash = (
            hash_password(password) if password is not None else str(existing["password_hash"])
        )
        new_role = normalized_role or str(existing["role"])
        new_disabled = int(disabled) if disabled is not None else int(existing["disabled"])
        conn.execute(
            "UPDATE users SET password_hash = ?, role = ?, disabled = ? WHERE id = ?",
            (new_hash, new_role, new_disabled, user_id),
        )
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    assert row is not None
    if password is not None or (disabled is not None and disabled):
        revoke_user_sessions(user_id, db_path=db_path)
    return _row_to_user(row)


def delete_user(user_id: int, db_path: Path | None = None) -> UserRecord:
    """Удаляет пользователя; последний активный администратор не удаляется."""
    from app.services.auth import revoke_user_sessions

    with service_db_session(db_path) as conn:
        existing = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if existing is None:
            raise AppError(
                code="user_not_found",
                message=f"Пользователь id={user_id} не найден",
                http_status=404,
            )
        active_admins = conn.execute(
            "SELECT COUNT(*) AS cnt FROM users WHERE role = 'admin' AND disabled = 0 AND id != ?",
            (user_id,),
        ).fetchone()
        assert active_admins is not None
        if (
            str(existing["role"]) == "admin"
            and not existing["disabled"]
            and int(active_admins["cnt"]) == 0
        ):
            raise AppError(
                code="last_admin",
                message="Нельзя удалить последнего активного администратора",
                http_status=409,
            )
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    revoke_user_sessions(user_id, db_path=db_path)
    return _row_to_user(existing)


def bootstrap_admin(db_path: Path | None = None) -> bool:
    """Создает администратора admin при первом старте с пустой таблицей users.

    Пароль берется из config.ini ([security] admin_initial_password), по
    умолчанию admin; его необходимо сменить при первом входе.
    """
    if count_users(db_path) > 0:
        return False
    password = get_settings().admin_initial_password or BOOTSTRAP_ADMIN_LOGIN
    create_user(BOOTSTRAP_ADMIN_LOGIN, password, role="admin", db_path=db_path)
    logger.warning(
        "Создан администратор '%s' со стандартным паролем из config.ini - "
        "смените пароль при первом входе (POST /api/auth/password)",
        BOOTSTRAP_ADMIN_LOGIN,
    )
    return True
