"""Pydantic-схемы API архивации файлов установок (Transat_Archive в веб-клиенте).

Направление archive - отправка в архив (Archive = 0 -> 1, строки данных
переезжают в <таблица>_archive), restore - возврат в основную таблицу.
Параметры отбора: старше N месяцев (older_than_months), оставить N свежих
файлов установки в основной таблице (keep_last), фильтры установки и
явный список File_ID (ручной режим).
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.services.file_archive import MAX_KEEP_LAST, MAX_OLDER_THAN_MONTHS


class FileArchiveBaseRequest(BaseModel):
    """Общие параметры отбора файлов для перемещения."""

    database: str | None = None
    older_than_months: int = Field(default=0, ge=0, le=MAX_OLDER_THAN_MONTHS)
    keep_last: int = Field(default=0, ge=0, le=MAX_KEEP_LAST)
    machine_name: str = Field(default="", max_length=200)
    machine_type: str = Field(default="", max_length=200)
    tables: dict[str, str] = Field(default_factory=dict)


class FileArchivePreviewRequest(FileArchiveBaseRequest):
    """Предпросмотр: список файлов, попадающих под параметры, без изменений."""

    direction: Literal["archive", "restore"] = "archive"
    file_ids: list[Any] = Field(default_factory=list, max_length=10000)


class FileArchiveRunRequest(FileArchiveBaseRequest):
    """Запуск отправки файлов в архив.

    file_ids - явный список (ручной режим, возраст и keep_last не применяются);
    dry_run=True - только отчет без изменения БД; auto_create - создавать
    недостающие архивные таблицы по образцу основных.
    """

    file_ids: list[Any] = Field(default_factory=list, max_length=10000)
    dry_run: bool = False
    auto_create: bool = False
    stop_on_error: bool = False


class FileArchiveRestoreRequest(FileArchiveBaseRequest):
    """Запуск возврата файлов из архива в основную таблицу.

    file_ids - явный список; без списка - все архивные файлы (Archive <> 0)
    под фильтрами установки. older_than_months и keep_last для возврата не
    применяются (не имеют смысла в обратном направлении). dry_run=True -
    только отчет.
    """

    file_ids: list[Any] = Field(default_factory=list, max_length=10000)
    dry_run: bool = False
    stop_on_error: bool = False


class ArchiveCandidateItem(BaseModel):
    """Файл, попадающий под параметры перемещения (предпросмотр)."""

    file_id: Any = None
    filename: str = ""
    date: Any = None
    machine_name: str | None = None
    machine_type: str | None = None
    machine_ip: str | None = None
    archive: Any = 0
    reason: str = ""


class FileMoveOutcomeItem(BaseModel):
    """Итог перемещения одного файла."""

    file_id: Any = None
    filename: str = ""
    machine_name: str | None = None
    machine_type: str | None = None
    moved: bool = False
    rows: int = 0
    tables: dict[str, int] = Field(default_factory=dict)
    error: str | None = None


class FileArchiveResponse(BaseModel):
    """Сводка прогона архивации/восстановления (или предпросмотра)."""

    direction: Literal["archive", "restore"]
    dry_run: bool = False
    candidates: list[ArchiveCandidateItem] = Field(default_factory=list)
    outcomes: list[FileMoveOutcomeItem] = Field(default_factory=list)
    moved: int = 0
    failed: int = 0
    rows: int = 0
    older_than_months: int = 0
    keep_last: int = 0
    cutoff: str | None = None
    duration_ms: int = 0


class FileArchiveJobPayload(BaseModel):
    """Параметры отбора для задания планировщика типа file_archive.

    Совпадает с payload, который валидирует jobs.validate_job_payload:
    расписание задается на конце /api/jobs, подключение - в connection_id
    самого задания.
    """

    database: str | None = None
    older_than_months: int = Field(default=0, ge=0, le=MAX_OLDER_THAN_MONTHS)
    keep_last: int = Field(default=0, ge=0, le=MAX_KEEP_LAST)
    machine_name: str = Field(default="", max_length=200)
    machine_type: str = Field(default="", max_length=200)
    tables: dict[str, str] = Field(default_factory=dict)
    auto_create: bool = False
    stop_on_error: bool = False
