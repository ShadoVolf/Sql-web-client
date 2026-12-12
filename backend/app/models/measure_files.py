"""Pydantic-схемы API просмотра файлов измерений с установок (Этап 20).

Структура повторяет паттерн десктопного проекта Temperature_Measure
(DashBoard_New): журнал файлов установок (saunders), справочник установок
(machines), метаданные файлов (files) и таблицы данных по типу установки.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class MachineItem(BaseModel):
    """Установка (справочник machines): тип, IP, серийный номер, поверка."""

    id: Any = None
    name: str = ""
    function: str | None = None
    ip: str | None = None
    type: str | None = None
    serial_n: str | None = None
    m_type: str | None = None
    poverka: Any = None
    call_date: Any = None


class MachinesListResponse(BaseModel):
    items: list[MachineItem] = Field(default_factory=list)


class MeasureFileItem(BaseModel):
    """Строка журнала файлов: File_ID, имя, дата, установка, тип, архив."""

    file_id: Any = None
    filename: str = ""
    date: Any = None
    archive: Any = None
    machine_name: str | None = None
    machine_type: str | None = None
    machine_serial: str | None = None
    machine_ip: str | None = None
    machine_id: Any = None
    size: Any = None


class MeasureFileListResponse(BaseModel):
    items: list[MeasureFileItem] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 50
    machine_types: list[str] = Field(default_factory=list)


class MeasureFileDetail(BaseModel):
    """Карточка файла: метаданные, установка, таблица данных по типу."""

    file_id: Any = None
    filename: str = ""
    date: Any = None
    archive: Any = None
    size: Any = None
    machine: dict[str, Any] = Field(default_factory=dict)
    machine_type: str | None = None
    data_table: str | None = None
    data_rows_total: int = 0


class MeasureFileRowsResponse(BaseModel):
    """Страница строк данных файла из таблицы его типа установки."""

    file_id: Any = None
    filename: str = ""
    table: str
    table_kind: str | None = None
    columns: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 100


class MeasureFileExportRequest(BaseModel):
    """Параметры формирования файла по данным БД (Этап 20).

    Данные выбираются по filename / file_id / machine_name / machine_type -
    как выборка файла в Temperature_Measure (File_Select.py), но фильтры
    применяются на сервере при выгрузке.
    """

    database: str | None = None
    filename: str = ""
    file_id: Any = None
    machine_name: str = ""
    machine_type: str = ""
    include_rows: bool = True
    format: Literal["csv", "xlsx"] = "csv"
    max_rows: int = Field(default=50000, ge=1, le=200000)
    max_files: int = Field(default=500, ge=1, le=5000)
    tables: dict[str, str] = Field(default_factory=dict)
