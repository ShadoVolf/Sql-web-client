"""Pydantic-схемы API дизайнера таблиц (Этап 29): изменение структуры и предпросмотр DDL."""

from __future__ import annotations

from pydantic import BaseModel, Field

from app.models.create_table import ColumnSpec


class AlterTableRequest(BaseModel):
    """Запрос на изменение структуры существующей таблицы.

    Передается целевая структура целиком: сервер сравнивает её с текущей
    структурой и строит только нужные ALTER-операторы (добавление, удаление,
    изменение колонок, переименование таблицы). dry_run возвращает операторы
    без выполнения.
    """

    database: str | None = None
    table: str = Field(..., min_length=1, max_length=128)
    new_name: str | None = Field(default=None, min_length=1, max_length=128)
    columns: list[ColumnSpec] = Field(..., min_length=1, max_length=300)
    dry_run: bool = False


class AlterTableResponse(BaseModel):
    """Итог изменения структуры: выполненные (или предпросмотренные) операторы."""

    table: str
    new_table: str | None = None
    statements: list[str] = Field(default_factory=list)
    dry_run: bool = False
    duration_ms: int


class DdlPreviewRequest(BaseModel):
    """Запрос предпросмотра DDL без выполнения: тот же формат, что у создания."""

    database: str | None = None
    table: str = Field(..., min_length=1, max_length=128)
    columns: list[ColumnSpec] = Field(..., min_length=1, max_length=300)


class DdlPreviewResponse(BaseModel):
    """Собранный CREATE TABLE под диалект выбранного подключения."""

    table: str
    database: str | None = None
    ddl: str
    duration_ms: int
