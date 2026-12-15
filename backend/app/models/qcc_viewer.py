"""Pydantic-схемы API просмотра QCC (Настройки + Спецификации).

Ответ /view: сведения о файле, формат (версия/бэкенд чтения), сводка
таблиц, блок настроек (Setup в форме «Параметр | Значение» с разделами)
и блок спецификаций (Tests со строкой на тип измерения).
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class QccFileInfo(BaseModel):
    """Файл QCC: путь, размер, время изменения, источник выбора."""

    path: str
    name: str = ""
    size_bytes: int = 0
    size_mb: float = 0.0
    modified: str | None = None
    source: str = "server"


class QccFormatInfo(BaseModel):
    """Формат файла: бэкенд чтения и версия формата QCC (таблица Version)."""

    backend: str | None = None
    revision: Any = None
    rev_id: Any = None


class QccTableSummary(BaseModel):
    """Сводка по таблице файла: строки и колонки."""

    name: str
    rows: int = 0
    columns: int = 0


class QccSettingsItem(BaseModel):
    """Строка таблицы настроек: параметр и значение (setup, 1 строка ~250 колонок)."""

    parameter: str
    label: str
    value: Any = None
    display: str = "—"
    boolean: bool = False


class QccSettingsSection(BaseModel):
    """Раздел настроек: основные, паразитные режимы 1-4, ДЛД шаги 1-35."""

    key: str
    title: str
    items: list[QccSettingsItem] = Field(default_factory=list)


class QccSettingsBlock(BaseModel):
    """Блок настроек: таблица Setup, развернутая в «Параметр | Значение»."""

    table: str | None = None
    note: str | None = None
    total: int = 0
    rows_in_file: int | None = None
    sections: list[QccSettingsSection] = Field(default_factory=list)


class QccSpecColumn(BaseModel):
    """Колонка таблицы спецификаций: имя в файле и русская подпись."""

    name: str
    label: str
    boolean: bool = False


class QccSpecificationsBlock(BaseModel):
    """Блок спецификаций: таблица Tests, строка = тип измерения (FR, C1, Q...)."""

    table: str | None = None
    note: str | None = None
    columns: list[QccSpecColumn] = Field(default_factory=list)
    rows: list[dict[str, Any]] = Field(default_factory=list)
    measurement_type_labels: dict[str, str] = Field(default_factory=dict)


class QccViewResponse(BaseModel):
    """Представление файла QCC целиком."""

    file: QccFileInfo
    format: QccFormatInfo | None = None
    tables: list[QccTableSummary] = Field(default_factory=list)
    settings: QccSettingsBlock = Field(default_factory=QccSettingsBlock)
    specifications: QccSpecificationsBlock = Field(default_factory=QccSpecificationsBlock)
    duration_ms: int = 0


class QccUploadItem(BaseModel):
    """Загруженный .qcc из списка (upload_dir и upload_dir/qcc)."""

    path: str
    name: str = ""
    size_bytes: int = 0
    modified: str | None = None


class QccListResponse(BaseModel):
    """Список загруженных файлов + лимиты загрузки."""

    files: list[QccUploadItem] = Field(default_factory=list)
    limits: dict[str, Any] = Field(default_factory=dict)
