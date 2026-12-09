"""REST API управления пользователями: только для роли admin (P8.1, P8.2)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, status

from app.api.deps import require_admin
from app.core.errors import AppError
from app.models.auth import UserCreate, UserInfo, UserUpdate
from app.services.audit import log_operation, resolve_request_user
from app.services.users import delete_user, list_users, update_user

router = APIRouter(
    prefix="/api/users",
    tags=["users"],
    dependencies=[Depends(require_admin)],
)


@router.get("", response_model=list[UserInfo])
async def api_list_users() -> list[UserInfo]:
    return [
        UserInfo(
            id=user.id,
            login=user.login,
            role=user.role,
            disabled=user.disabled,
            created_at=user.created_at,
        )
        for user in list_users()
    ]


@router.post("", response_model=UserInfo, status_code=status.HTTP_201_CREATED)
async def api_create_user(payload: UserCreate, request: Request) -> UserInfo:
    """Создает пользователя; факт пишется в operation_log (P8.7)."""
    from app.services.users import create_user

    created = create_user(payload.login, payload.password, payload.role)
    log_operation(
        user=resolve_request_user(request),
        connection_id=None,
        action="user_create",
        object_name=created.login,
        details={"role": created.role},
    )
    return UserInfo(
        id=created.id,
        login=created.login,
        role=created.role,
        disabled=created.disabled,
        created_at=created.created_at,
    )


@router.put("/{user_id}", response_model=UserInfo)
async def api_update_user(user_id: int, payload: UserUpdate, request: Request) -> UserInfo:
    """Обновляет роль, блокировку или пароль; смена отзывает сессии (P8.1)."""
    updated = update_user(
        user_id,
        role=payload.role,
        disabled=payload.disabled,
        password=payload.password,
    )
    log_operation(
        user=resolve_request_user(request),
        connection_id=None,
        action="user_update",
        object_name=updated.login,
        details={
            "role": updated.role,
            "disabled": updated.disabled,
            "password_changed": payload.password is not None,
        },
    )
    return UserInfo(
        id=updated.id,
        login=updated.login,
        role=updated.role,
        disabled=updated.disabled,
        created_at=updated.created_at,
    )


@router.delete("/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def api_delete_user(user_id: int, request: Request) -> None:
    """Удаляет пользователя; последний активный администратор защищен (P8.2)."""
    actor = resolve_request_user(request)
    if int(getattr(request.state, "user_id", 0) or 0) == user_id:
        raise AppError(
            code="cannot_delete_self",
            message="Нельзя удалить собственную учетную запись",
            http_status=409,
        )
    removed = delete_user(user_id)
    log_operation(
        user=actor,
        connection_id=None,
        action="user_delete",
        object_name=removed.login,
    )
