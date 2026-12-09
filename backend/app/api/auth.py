"""REST API авторизации: вход, обновление и выход из сессии (P8.1)."""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.models.auth import (
    ChangePasswordRequest,
    LoginRequest,
    LogoutResponse,
    MeResponse,
    RefreshRequest,
    TokenPairResponse,
)
from app.services.audit import resolve_request_user
from app.services.auth import (
    change_password as change_password_service,
)
from app.services.auth import (
    login as login_service,
)
from app.services.auth import (
    refresh_tokens,
    revoke_session,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _user_agent(request: Request) -> str | None:
    return request.headers.get("user-agent")


@router.post("/login", response_model=TokenPairResponse)
async def api_login(payload: LoginRequest, request: Request) -> TokenPairResponse:
    """Вход по логину и паролю; факт входа пишется в журнал входов (P8.7)."""
    pair = login_service(
        payload.login,
        payload.password,
        ip=_client_ip(request),
        user_agent=_user_agent(request),
    )
    return TokenPairResponse(**pair)


@router.post("/refresh", response_model=TokenPairResponse)
async def api_refresh(payload: RefreshRequest, request: Request) -> TokenPairResponse:
    """Обновляет пару токенов: ротация refresh-токена (P8.1)."""
    pair = refresh_tokens(
        payload.refresh_token,
        ip=_client_ip(request),
        user_agent=_user_agent(request),
    )
    return TokenPairResponse(**pair)


@router.post("/logout", response_model=LogoutResponse)
async def api_logout(payload: RefreshRequest, request: Request) -> LogoutResponse:
    """Выход: refresh-сессия отзывается (P8.1)."""
    revoked = revoke_session(
        payload.refresh_token,
        user=resolve_request_user(request),
        ip=_client_ip(request),
        user_agent=_user_agent(request),
    )
    return LogoutResponse(ok=True, revoked=revoked)


@router.get("/me", response_model=MeResponse)
async def api_me(request: Request) -> MeResponse:
    """Текущий пользователь из access-токена."""
    return MeResponse(
        id=int(getattr(request.state, "user_id", 0) or 0),
        login=str(getattr(request.state, "user", "anonymous")),
        role=str(getattr(request.state, "role", "viewer")),
    )


@router.post("/password", response_model=MeResponse)
async def api_change_password(payload: ChangePasswordRequest, request: Request) -> MeResponse:
    """Смена собственного пароля; все сессии отзываются (P8.1)."""
    user_id = int(getattr(request.state, "user_id", 0) or 0)
    change_password_service(user_id, payload.old_password, payload.new_password)
    # Сессии отозваны: клиенту нужно войти заново; ответ информационный
    return MeResponse(
        id=user_id,
        login=str(getattr(request.state, "user", "anonymous")),
        role=str(getattr(request.state, "role", "viewer")),
    )
