"""Pydantic-схемы REST API серверов приложений HTTP (задача 17)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field, field_validator


class HttpServerCreate(BaseModel):
    """Создание сервера приложений (панель «Настройки»)."""

    name: str = Field(..., min_length=1, max_length=120)
    base_url: str = Field(..., min_length=1, max_length=500)
    token: str = Field(default="", max_length=500)
    timeout_seconds: float = Field(default=10.0, ge=1.0, le=120.0)


class HttpServerUpdate(BaseModel):
    """Изменение сервера приложений; пустой token - не менять, None - убрать."""

    name: str | None = Field(default=None, min_length=1, max_length=120)
    base_url: str | None = Field(default=None, min_length=1, max_length=500)
    token: str | None = Field(default=None, max_length=500)
    timeout_seconds: float | None = Field(default=None, ge=1.0, le=120.0)


class HttpServerTestPayload(BaseModel):
    """Проверка доступности до сохранения (адрес из формы)."""

    base_url: str = Field(..., min_length=1, max_length=500)
    token: str = Field(default="", max_length=500)
    timeout_seconds: float = Field(default=5.0, ge=1.0, le=60.0)


class HttpServerResponse(BaseModel):
    """Сервер приложений без токена (только факт его наличия)."""

    id: int
    name: str
    base_url: str
    has_token: bool = False
    timeout_seconds: float = 10.0
    created_at: str = ""
    updated_at: str = ""


class HttpServerAvailability(BaseModel):
    """Результат проверки доступности сервера (как alerts, задача 9)."""

    ok: bool
    reachable: bool
    status: int | None = None
    latency_ms: int | None = None
    detail: str | None = None
    error: str | None = None
    hint: str | None = None


class HttpFileItem(BaseModel):
    """Строка таблицы Files выбранной БД (как ArchiveFiles.jsp: N, Название,
    Дата изменения, Размер КБ, Установка, ссылка на скачивание)."""

    file_id: Any = None
    name: str = ""
    path: str = ""
    date: str | None = None
    size: Any = None
    size_kb: float | None = None
    machine: str | None = None
    machine_name: str | None = None
    archive: Any = None
    download_url: str = ""

    @field_validator("date", "machine", mode="before")
    @classmethod
    def _coerce_text_columns(cls, value: Any) -> Any:
        """Колонки «Установка» (Machine/Machine_Type) и дата изменения
        (dater/Date) в разных БД бывают числовыми (MSSQL: Machine INTEGER = 8),
        а pydantic v2 не приводит int к str автоматически - раньше числовое
        значение ломало GET /api/http-servers/files ошибкой string_type
        (задача 21). Нестрочные значения приводятся к строке, None не меняется."""
        if value is None or isinstance(value, str):
            return value
        return str(value)


class HttpFilesListResponse(BaseModel):
    """Страница списка файлов таблицы Files выбранной БД."""

    items: list[HttpFileItem] = Field(default_factory=list)
    total: int = 0
    page: int = 1
    page_size: int = 50
    file_meta_table: str = "files"


class HttpFileCheckPayload(BaseModel):
    """Проверка наличия файла в выбранной БД (журнал saunders + таблица files)."""

    connection_id: int
    database: str | None = None
    name: str = Field(default="", max_length=300)
    file_id: str | None = Field(default=None, max_length=100)
    file_log_table: str | None = None
    file_meta_table: str | None = None


class HttpFileCheckResponse(BaseModel):
    """Итог проверки: найден ли файл в журнале saunders и метаданных files."""

    exists: bool
    in_file_log: bool = False
    in_file_meta: bool = False
    file_log_rows: list[dict[str, Any]] = Field(default_factory=list)
    file_meta_row: dict[str, Any] | None = None
    detail: str = ""


class HttpFileDownloadPayload(BaseModel):
    """Скачивание файла с сервера приложений.

    Ссылка строится как в списке файлов: <base_url>/<Path>/<Name>.zip;
    без Path - <base_url>/Archive/<установка>/<Name>.zip, где установка -
    machine_name (имя из machines) или нечисловое Machine (задача 22).
    """

    name: str = Field(..., min_length=1, max_length=300)
    path: str = Field(default="", max_length=500)
    file_id: str | None = Field(default=None, max_length=100)
    # Установка строки таблицы Files: Machine (значение колонки) и/или ее
    # имя из machines (machine_name) - для папки архива без Path
    machine: str | None = Field(default=None, max_length=200)
    machine_name: str | None = Field(default=None, max_length=200)
    # Проверка наличия файла в выбранной БД (если задано)
    connection_id: int | None = None
    database: str | None = None
    file_log_table: str | None = None
    file_meta_table: str | None = None
    # Подключать распакованные файлы как источники данных
    connect: bool = True


class HttpExtractedFile(BaseModel):
    """Распакованный из архива файл и созданное для него подключение."""

    filename: str
    kind: str
    size_bytes: int = 0
    connection_id: int | None = None
    connection_name: str | None = None
    error: str | None = None


class HttpFileDownloadResponse(BaseModel):
    """Итог скачивания: архив, распакованные файлы, подключения, проверка БД."""

    server_id: int
    url: str
    filename: str
    file_path: str | None = None
    size_bytes: int = 0
    duration_ms: int = 0
    extracted: list[HttpExtractedFile] = Field(default_factory=list)
    connections_created: int = 0
    db_check: HttpFileCheckResponse | None = None
