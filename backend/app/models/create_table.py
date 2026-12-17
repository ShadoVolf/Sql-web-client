"""Pydantic-схемы API создания таблиц из редактора колонок."""

from __future__ import annotations

from pydantic import BaseModel, Field


class ColumnSpec(BaseModel):
    """Одна колонка, описанная в визуальном редакторе."""

    name: str = Field(..., min_length=1, max_length=128)
    base_type: str = Field(..., min_length=2, max_length=32)
    length: int | None = Field(default=None, ge=1, le=10000)
    precision: int = Field(default=10, ge=1, le=38)
    scale: int = Field(default=0, ge=0, le=18)
    primary_key: bool = False
    nullable: bool = True
    unique: bool = False
    autoincrement: bool = False
    default: str | None = Field(default=None, max_length=255)


class CreateTableRequest(BaseModel):
    """Запрос на создание таблицы в выбранной базе подключения."""

    database: str | None = None
    table: str = Field(..., min_length=1, max_length=128)
    columns: list[ColumnSpec] = Field(..., min_length=1, max_length=300)


class CreateTableResponse(BaseModel):
    """Итог: имя созданной таблицы и выполненный DDL."""

    table: str
    database: str | None = None
    ddl: str
    duration_ms: int
