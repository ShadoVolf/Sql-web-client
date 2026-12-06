"""Шифрование секретов (паролей подключений) с помощью Fernet (P1.9)."""

from __future__ import annotations

import base64
import binascii
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import get_settings
from app.core.errors import AppError

logger = logging.getLogger(__name__)


def _normalize_fernet_key(raw_key: str) -> bytes:
    """Приводит ключ из .env к корректному 32-байтовому URL-safe base64 ключу Fernet."""
    candidate = raw_key.strip().encode("utf-8")
    try:
        decoded = base64.urlsafe_b64decode(candidate)
        if len(decoded) == 32 and base64.urlsafe_b64encode(decoded) == candidate:
            return candidate
    except (binascii.Error, ValueError):
        pass
    digest = hashlib.sha256(candidate).digest()
    return base64.urlsafe_b64encode(digest)


def _get_fernet(key: str | None = None) -> Fernet:
    raw = key if key is not None else get_settings().fernet_key
    if raw == "change-me-fernet":
        logger.debug("Используется демонстрационный FERNET_KEY; задайте свой ключ в .env")
    return Fernet(_normalize_fernet_key(raw))


def generate_fernet_key() -> str:
    """Генерирует новый ключ Fernet в строковом представлении."""
    return Fernet.generate_key().decode("ascii")


def encrypt_secret(plaintext: str, key: str | None = None) -> str:
    """Шифрует пароль подключения; пустая строка возвращается как пустая."""
    if not plaintext:
        return ""
    return _get_fernet(key).encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(token: str, key: str | None = None) -> str:
    """Расшифровывает пароль подключения."""
    if not token:
        return ""
    try:
        return _get_fernet(key).decrypt(token.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise AppError(
            code="decrypt_error",
            message="Не удалось расшифровать пароль подключения: проверьте FERNET_KEY",
            http_status=500,
        ) from exc
