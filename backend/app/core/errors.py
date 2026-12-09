"""Глобальные обработчики ошибок: единый JSON-ответ для всех исключений."""

import logging

from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)


class AppError(Exception):
    """Ошибку приложения с понятным текстом возвращает как есть."""

    def __init__(
        self,
        code: str,
        message: str,
        http_status: int = 400,
        details: dict[str, object] | None = None,
    ) -> None:
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details
        super().__init__(message)


def install_error_handlers(app: FastAPI) -> None:
    """Регистрирует обработчики: сбой изолируется, сервер продолжает работу."""

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        payload: dict[str, object] = {"code": exc.code, "message": exc.message}
        if exc.details is not None:
            payload["details"] = exc.details
        return JSONResponse(
            status_code=exc.http_status,
            content=jsonable_encoder({"error": payload}),
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            content=jsonable_encoder(
                {
                    "error": {
                        "code": "validation_error",
                        "message": "Некорректные параметры запроса",
                        "details": exc.errors(),
                    }
                }
            ),
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        # Изоляция сбоев: ошибка одного запроса не останавливает сервер.
        logger.exception("Необработанная ошибка на %s %s", request.method, request.url.path)
        # Необработанные сбои дублируются в error_log (P7.2); сбой журналирования
        # не должен помешать ответу клиенту.
        try:
            from app.services.audit import log_error, resolve_request_user

            log_error(
                user=resolve_request_user(request),
                connection_id=None,
                source="api",
                message=str(exc) or type(exc).__name__,
                error_code="internal_error",
                exc=exc,
                context={"method": request.method, "path": request.url.path},
            )
        except Exception:
            logger.warning("Не удалось записать необработанную ошибку в error_log", exc_info=True)
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content=jsonable_encoder(
                {
                    "error": {
                        "code": "internal_error",
                        "message": "Внутренняя ошибка сервера",
                    }
                }
            ),
        )
