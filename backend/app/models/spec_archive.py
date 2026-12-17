"""Pydantic-схемы API архива спецификаций.

Направление archive - отправка выбранных спецификаций в архив (строки
переезжают в specification_archive), restore - возврат в основную
таблицу. В архив идут ТОЛЬКО выбранные строки (row_ids); параметров
авто-отбора по возрасту нет.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.services.spec_archive import ROW_PREVIEW_DEFAULT, ROW_PREVIEW_MAX


class SpecArchivePreviewRequest(BaseModel):
    """Предпросмотр: карточки строк без изменений БД."""

    database: str | None = None
    direction: Literal["archive", "restore"] = "archive"
    tables: dict[str, str] = Field(default_factory=dict)
    key_column: str = Field(default="", max_length=128)
    limit: int = Field(default=ROW_PREVIEW_DEFAULT, ge=1, le=ROW_PREVIEW_MAX)


class SpecArchiveRunRequest(BaseModel):
    """Запуск переноса выбранных спецификаций.

    row_ids - значения ключа выбранных строк (обязательны: только
    выбранные спецификации уходят в архив/возвращаются). dry_run=True -
    только отчет без изменения БД; auto_create - создавать недостающую
    архивную таблицу по образцу основной.
    """

    database: str | None = None
    tables: dict[str, str] = Field(default_factory=dict)
    key_column: str = Field(default="", max_length=128)
    row_ids: list[Any] = Field(..., min_length=1, max_length=10000)
    dry_run: bool = False
    auto_create: bool = False
    stop_on_error: bool = False


class RowCandidateItem(BaseModel):
    """Строка-кандидат предпросмотра (ключ + карточка колонок-меток)."""

    row_id: Any = None
    display: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""


class RowMoveOutcomeItem(BaseModel):
    """Итог переноса одной выбранной строки."""

    row_id: Any = None
    moved: bool = False
    rows: int = 0
    tables: dict[str, int] = Field(default_factory=dict)
    error: str | None = None


class SpecArchiveResponse(BaseModel):
    """Сводка предпросмотра/переноса выбранных спецификаций."""

    direction: Literal["archive", "restore"]
    dry_run: bool = False
    tables: list[dict[str, str]] = Field(default_factory=list)
    key_column: str = ""
    candidates: list[RowCandidateItem] = Field(default_factory=list)
    outcomes: list[RowMoveOutcomeItem] = Field(default_factory=list)
    moved: int = 0
    failed: int = 0
    rows: int = 0
    duration_ms: int = 0
