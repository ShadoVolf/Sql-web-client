"""Pydantic-схемы API записи структуры таблиц в таблицу БД (Этап 30)."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

ArchiveMode = Literal["append", "replace"]


class ArchiveTableSpec(BaseModel):
    """Одна таблица-источник для записи в архивную таблицу БД."""

    connection_id: int = Field(..., ge=1)
    database: str | None = None
    table: str = Field(..., min_length=1, max_length=256)
    include_data: bool = False
    max_rows: int = Field(default=50000, ge=1, le=200000)


class ArchiveTarget(BaseModel):
    """Куда записывать: подключение, база и имя архивной таблицы."""

    connection_id: int = Field(..., ge=1)
    database: str | None = None
    table: str = Field(..., min_length=1, max_length=128)
    mode: ArchiveMode = "append"
    auto_create: bool = True


class TableArchiveRequest(BaseModel):
    """Запрос записи структуры выбранных таблиц (с данными или без) в таблицу БД."""

    sources: list[ArchiveTableSpec] = Field(..., min_length=1, max_length=100)
    target: ArchiveTarget


class ArchivedTableInfo(BaseModel):
    """Итог записи одной таблицы-источника."""

    connection_id: int
    database: str | None = None
    table: str
    ddl_length: int
    data_rows: int
    data_length: int


class TableArchiveResponse(BaseModel):
    """Итог записи: что записано, сколько строк вставлено/удалено."""

    target_table: str
    target_database: str | None = None
    target_connection_id: int
    archived: list[ArchivedTableInfo] = Field(default_factory=list)
    inserted: int
    deleted: int
    duration_ms: int
