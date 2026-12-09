"""Зависимости FastAPI для проверки ролей на эндпоинтах (P8.2).

Проверка входа выполняется auth-промежуточным слоем (main.py), который кладет
в request.state.user и request.state.role данные access-токена. Зависимости
здесь проверяют старшинство роли: viewer < editor < admin. При выключенном
auth_required (локальная разработка, тесты) все проверки проходят как admin.
"""

from __future__ import annotations

from fastapi import Request

from app.core.auth import ROLE_RANK
from app.core.config import get_settings
from app.core.errors import AppError
from app.services.connections import ensure_connection_access, get_connection


def current_role(request: Request) -> str:
    """Роль текущего запроса: из access-токена или заголовков обратной совместимости."""
    state_role = getattr(request.state, "role", None)
    if isinstance(state_role, str) and state_role:
        return state_role
    header_role = request.headers.get("X-Role", "").strip().lower()
    if header_role in ROLE_RANK:
        return header_role
    return "admin"


def require_role(minimum: str):
    """Фабрика зависимостей: запрос отклоняется с 403 при недостаточной роли."""

    def dependency(request: Request) -> None:
        if not get_settings().auth_required:
            return  # режим разработки/тестов: проверка ролей отключена
        role = current_role(request)
        if ROLE_RANK.get(role, -1) < ROLE_RANK.get(minimum, 99):
            raise AppError(
                code="forbidden",
                message=f"Недостаточно прав: требуется роль {minimum}, у вас {role}",
                http_status=403,
                details={"role": role, "required": minimum},
            )

    return dependency


require_viewer = require_role("viewer")
require_editor = require_role("editor")
require_admin = require_role("admin")


def visible_connection(connection_id: int, request: Request) -> None:
    """Проверяет видимость подключения {connection_id} текущей роли (P8.6).

    Подключение недоступно роли ниже его min_role; в ответе - 404, чтобы
    не раскрывать факт существования подключения.
    """
    if not get_settings().auth_required:
        return
    stored = get_connection(connection_id)
    ensure_connection_access(stored, current_role(request))
