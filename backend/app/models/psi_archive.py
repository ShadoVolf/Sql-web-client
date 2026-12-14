"""Pydantic-схемы API архива ПСИ | Протоколы.

Направление archive - отправка выбранных протоколов в архив (строки
psidata и psidatatemp переезжают в psidata_archive/psidatatemp_archive),
restore - возврат в основные таблицы. В архив идут ТОЛЬКО выбранные
протоколы (row_ids); параметров авто-отбора по возрасту нет.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.services.psi_archive import ROW_PREVIEW_DEFAULT, ROW_PREVIEW_MAX


class PsiArchivePreviewRequest(BaseModel):
    """Предпросмотр: карточки протоколов без изменений БД."""

    database: str | None = None
    direction: Literal["archive", "restore"] = "archive"
    tables: dict[str, str] = Field(default_factory=dict)
    key_column: str = Field(default="", max_length=128)
    limit: int = Field(default=ROW_PREVIEW_DEFAULT, ge=1, le=ROW_PREVIEW_MAX)


class PsiArchiveRunRequest(BaseModel):
    """Запуск переноса выбранных протоколов ПСИ.

    row_ids - значения ключа выбранных протоколов (обязательны: только
    выбранные протоколы уходят в архив/возвращаются). dry_run=True -
    только отчет без изменения БД; auto_create - создавать недостающие
    архивные таблицы по образцу основных.
    """

    database: str | None = None
    tables: dict[str, str] = Field(default_factory=dict)
    key_column: str = Field(default="", max_length=128)
    row_ids: list[Any] = Field(..., min_length=1, max_length=10000)
    dry_run: bool = False
    auto_create: bool = False
    stop_on_error: bool = False


class PsiRowCandidateItem(BaseModel):
    """Протокол-кандидат предпросмотра (ключ + карточка колонок-меток)."""

    row_id: Any = None
    display: dict[str, Any] = Field(default_factory=dict)
    reason: str = ""


class PsiRowMoveOutcomeItem(BaseModel):
    """Итог переноса одного выбранного протокола."""

    row_id: Any = None
    moved: bool = False
    rows: int = 0
    tables: dict[str, int] = Field(default_factory=dict)
    error: str | None = None


class PsiArchiveResponse(BaseModel):
    """Сводка предпросмотра/переноса выбранных протоколов ПСИ."""

    direction: Literal["archive", "restore"]
    dry_run: bool = False
    tables: list[dict[str, str]] = Field(default_factory=list)
    key_column: str = ""
    candidates: list[PsiRowCandidateItem] = Field(default_factory=list)
    outcomes: list[PsiRowMoveOutcomeItem] = Field(default_factory=list)
    moved: int = 0
    failed: int = 0
    rows: int = 0
    duration_ms: int = 0
