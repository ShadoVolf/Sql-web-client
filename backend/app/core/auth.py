"""Авторизация: bcrypt-хэши паролей и JWT-сессии (P8.1).

JWT-ключ (secret_key) и ключ шифрования паролей подключений (fernet_key) -
разные параметры конфигурации и разные ключи (P8.3). Токены двух типов:
короткоживущий access и долгоживущий refresh (хранится отзываемым в
служебной БД, см. services/auth.py).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from passlib.context import CryptContext

from app.core.config import get_settings
from app.core.errors import AppError

# Роли и их старшинство: viewer < editor < admin (P8.2)
ROLE_RANK: dict[str, int] = {"viewer": 0, "editor": 1, "admin": 2}
VALID_ROLES: tuple[str, ...] = ("admin", "editor", "viewer")

ACCESS_TYPE = "access"
REFRESH_TYPE = "refresh"

_pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")


def hash_password(password: str) -> str:
    """Bcrypt-хэш пароля для таблицы users."""
    return _pwd_context.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    """Проверяет пароль против bcrypt-хэша; битый хэш означает несовпадение."""
    try:
        return _pwd_context.verify(password, password_hash)
    except (ValueError, TypeError):
        return False


def _token_error(code: str, message: str) -> AppError:
    return AppError(code=code, message=message, http_status=401)


def _encode_token(payload: dict[str, Any]) -> str:
    return jwt.encode(payload, get_settings().secret_key, algorithm="HS256")


def _decode_token(token: str, expected_type: str) -> dict[str, Any]:
    try:
        payload = jwt.decode(token, get_settings().secret_key, algorithms=["HS256"])
    except jwt.ExpiredSignatureError as exc:
        raise _token_error("token_expired", "Срок действия сессии истек, войдите заново") from exc
    except jwt.InvalidTokenError as exc:
        raise _token_error("invalid_token", "Некорректный токен авторизации") from exc
    if payload.get("type") != expected_type:
        raise _token_error("invalid_token", "Токен не подходит для этой операции")
    return payload


def create_access_token(login: str, role: str, user_id: int) -> tuple[str, datetime]:
    """Короткоживущий access-токен: содержимое проверяется без обращения к БД."""
    settings = get_settings()
    expires_at = datetime.now(UTC) + timedelta(minutes=settings.access_token_minutes)
    payload = {
        "sub": login,
        "uid": user_id,
        "role": role,
        "type": ACCESS_TYPE,
        "iat": datetime.now(UTC),
        "exp": expires_at,
    }
    return _encode_token(payload), expires_at


def create_refresh_token(login: str, role: str, user_id: int) -> tuple[str, str, datetime]:
    """Долгоживущий refresh-токен; возвращает токен, его jti и срок действия.

    jti нужен для отзыва сессии в служебной БД (services/auth.py).
    """
    settings = get_settings()
    expires_at = datetime.now(UTC) + timedelta(days=settings.refresh_token_days)
    jti = uuid.uuid4().hex
    payload = {
        "sub": login,
        "uid": user_id,
        "role": role,
        "type": REFRESH_TYPE,
        "jti": jti,
        "iat": datetime.now(UTC),
        "exp": expires_at,
    }
    return _encode_token(payload), jti, expires_at


def decode_access_token(token: str) -> dict[str, Any]:
    """Расшифровывает access-токен; ошибка дает 401."""
    return _decode_token(token, ACCESS_TYPE)


def decode_refresh_token(token: str) -> dict[str, Any]:
    """Расшифровывает refresh-токен; ошибка дает 401."""
    return _decode_token(token, REFRESH_TYPE)
