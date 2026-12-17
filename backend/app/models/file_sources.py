"""Pydantic-схемы API просмотра файлов-источников MDB/MDT/DBF (Этап 21)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class FileSourceTableItem(BaseModel):
    """Таблица файла-источника: имя, тип, число строк, тип файла измерений."""

    name: str
    table_type: str = "table"
    rows: int | None = None
    file_type: str | None = None


class FileSourceTablesResponse(BaseModel):
    """Список таблиц файла-источника и тип файла измерений."""

    connection_id: int
    file_type: str | None = None
    file_type_label: str | None = None
    tables: list[FileSourceTableItem] = Field(default_factory=list)


class FileSourceParsedRow(BaseModel):
    """Строка основных параметров: Позиции | Temp | Freq | R | Q | C0 | C1 | L | Rsp1 | Frsp1.

    extra - значения условных колонок файла (F0L_MHZ/FL_MHZ для MDT,
    FL и SSCAN_FS*/SSCAN_RS* для DBF), ключи совпадают с именами колонок.
    """

    position: str = ""
    temp: float | None = None
    freq: float | None = None
    r: float | None = None
    q: float | None = None
    c0: float | None = None
    c1: float | None = None
    l: float | None = None  # noqa: E741 - поле API (индуктивность L)
    rsp1: float | None = None
    frsp1: float | None = None
    extra: dict[str, float | None] = Field(default_factory=dict)


class FileSourceDataResponse(BaseModel):
    """Содержимое таблицы файла-источника: сырые строки + разобранные параметры."""

    table: str
    file_type: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    total: int = 0
    parsed: list[FileSourceParsedRow] = Field(default_factory=list)
    extra_columns: list[str] = Field(default_factory=list)
