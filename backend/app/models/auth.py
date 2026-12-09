"""Pydantic-схемы авторизации и управления пользователями (P8.1, P8.2)."""

from __future__ import annotations

from pydantic import BaseModel, Field


class LoginRequest(BaseModel):
    """Запрос входа: логин и пароль."""

    login: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=1, max_length=200)


class RefreshRequest(BaseModel):
    """Запрос обновления пары токенов или выхода."""

    refresh_token: str = Field(..., min_length=10, max_length=4096)


class ChangePasswordRequest(BaseModel):
    """Смена собственного пароля."""

    old_password: str = Field(..., min_length=1, max_length=200)
    new_password: str = Field(..., min_length=4, max_length=200)


class UserInfo(BaseModel):
    """Публичные данные пользователя."""

    id: int
    login: str
    role: str
    disabled: bool = False
    created_at: str | None = None


class TokenPairResponse(BaseModel):
    """Пара JWT-токенов и данные пользователя."""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    user: UserInfo


class MeResponse(BaseModel):
    """Текущий пользователь по access-токену."""

    id: int
    login: str
    role: str


class LogoutResponse(BaseModel):
    """Результат выхода: отозвана ли refresh-сессия."""

    ok: bool
    revoked: bool


class UserCreate(BaseModel):
    """Создание пользователя (admin)."""

    login: str = Field(..., min_length=1, max_length=100)
    password: str = Field(..., min_length=4, max_length=200)
    role: str = Field(default="viewer", pattern="^(admin|editor|viewer)$")


class UserUpdate(BaseModel):
    """Обновление роли, блокировки или пароля пользователя (admin)."""

    role: str | None = Field(default=None, pattern="^(admin|editor|viewer)$")
    disabled: bool | None = None
    password: str | None = Field(default=None, min_length=4, max_length=200)


class LoginLogItem(BaseModel):
    """Запись журнала входов (P8.7)."""

    id: int
    ts: str
    user: str | None = None
    event: str
    ip: str | None = None
    user_agent: str | None = None
    details: str | None = None


class LoginLogPage(BaseModel):
    """Страница журнала входов."""

    items: list[LoginLogItem]
    total: int
