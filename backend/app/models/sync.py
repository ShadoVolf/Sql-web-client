"""Pydantic-схемы синхронизации данных (P6.1)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

SyncMode = Literal["replace", "upsert", "insert_missing", "track_changes"]
ChangeDetection = Literal["checksum", "mod_column"]

SYNC_MODES: tuple[str, ...] = ("replace", "upsert", "insert_missing", "track_changes")
KEYED_SYNC_MODES: tuple[str, ...] = ("upsert", "insert_missing", "track_changes")


class SyncEndpoint(BaseModel):
    """Точка синхронизации: подключение, база и таблица.

    Таблица может содержать схему через точку (dbo.users); database для
    MySQL - имя базы, для SQLite - вложенная схема (обычно null).
    """

    connection_id: int = Field(ge=1)
    database: str | None = Field(default=None, max_length=200)
    table: str = Field(min_length=1, max_length=300)


class SyncTaskOptions(BaseModel):
    """Дополнительные параметры прогона синхронизации."""

    batch_size: int = Field(default=500, ge=1, le=5000, description="Размер пакета строк")
    change_detection: ChangeDetection = Field(
        default="checksum",
        description="Способ поиска изменений в режиме track_changes",
    )
    mod_column: str | None = Field(
        default=None,
        max_length=300,
        description="Колонка модификации для change_detection=mod_column",
    )
    stop_on_error: bool = Field(
        default=False,
        description="Остановить прогон на первой ошибке строки (Этап 12)",
    )
    create_target_table: bool = Field(
        default=False,
        description=(
            "Создать таблицу приемника по структуре источника, если ее нет "
            "(Этап 24): пустое имя таблицы приемника означает «как у источника»"
        ),
    )
    auto_fix_types: bool = Field(
        default=True,
        description=(
            "Автокоррекция типов колонок приемника при первичной проверке "
            "(Этап 26): двоичные данные источника (rowversion/varbinary) "
            "меняют тип колонки приемника на VARBINARY/BLOB до переноса данных"
        ),
    )

    @model_validator(mode="after")
    def _check_mod_column(self) -> SyncTaskOptions:
        if self.change_detection == "mod_column" and not (self.mod_column or "").strip():
            raise ValueError(
                "options.mod_column: укажите колонку модификации "
                "(updated_at, version и т.п.) для отслеживания изменений"
            )
        if self.change_detection == "checksum" and self.mod_column:
            raise ValueError(
                "options.mod_column используется только при change_detection=mod_column"
            )
        return self


class SyncTaskCreate(BaseModel):
    """Параметры создания задачи синхронизации."""

    name: str = Field(min_length=1, max_length=200)
    source: SyncEndpoint
    target: SyncEndpoint
    mode: SyncMode
    key_columns: list[str] = Field(default_factory=list, max_length=20)
    column_map: dict[str, str] = Field(default_factory=dict)
    auto_add_columns: bool = True
    options: SyncTaskOptions = Field(default_factory=SyncTaskOptions)
    enabled: bool = True


class SyncTaskUpdate(BaseModel):
    """Частичное обновление задачи синхронизации."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    source: SyncEndpoint | None = None
    target: SyncEndpoint | None = None
    mode: SyncMode | None = None
    key_columns: list[str] | None = Field(default=None, max_length=20)
    column_map: dict[str, str] | None = None
    auto_add_columns: bool | None = None
    options: SyncTaskOptions | None = None
    enabled: bool | None = None


class SyncTaskResponse(BaseModel):
    """Публичное представление задачи синхронизации."""

    id: int
    name: str
    source: dict[str, Any]
    target: dict[str, Any]
    mode: SyncMode
    key_columns: list[str] = Field(default_factory=list)
    column_map: dict[str, str] = Field(default_factory=dict)
    auto_add_columns: bool = True
    options: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    source_name: str | None = None
    target_name: str | None = None
    running: bool = False
    created_at: str | None = None


class StructureColumnDiff(BaseModel):
    """Одна колонка в отчете сравнения структур (P6.2)."""

    source_column: str
    target_column: str
    source_type: str
    target_type: str | None = None
    suggested_type: str | None = None
    family: str | None = None


class StructureReport(BaseModel):
    """Отчет о сравнении структур таблиц источника и приемника (P6.2)."""

    source: dict[str, Any]
    target: dict[str, Any]
    mapping: dict[str, str]
    missing_in_target: list[StructureColumnDiff]
    missing_in_source: list[dict[str, str]]
    type_mismatches: list[StructureColumnDiff]
    would_fix_columns: list[dict[str, str]] = Field(
        default_factory=list,
        description="Колонки, тип которых будет исправлен автоматически (Этап 26)",
    )
    auto_fix_types: bool = True
    key_issues: list[str]
    can_sync: bool
    auto_add_columns: bool
    columns_to_add: list[StructureColumnDiff]


class SyncRunStartResponse(BaseModel):
    """Ответ запуска прогона синхронизации (обычного или пробного)."""

    sync_task_id: int
    run_id: int
    status: str = "running"
    message: str = "Синхронизация запущена; ход выполнения - в журнале прогонов"
    dry_run: bool = False


class SyncRunStartRequest(BaseModel):
    """Параметры запуска прогона (Этап 12).

    stop_on_error переопределяет опцию задачи для этого прогона: None -
    использовать options.stop_on_error задачи.
    """

    stop_on_error: bool | None = Field(default=None)


class SyncRunStopResponse(BaseModel):
    """Ответ на запрос остановки прогона (Этап 12)."""

    run_id: int
    stop_requested: bool = True
    message: str = "Сигнал остановки отправлен; прогон завершится между пакетами"
    summary: dict[str, Any] = Field(default_factory=dict)


class SyncRunningRunResponse(BaseModel):
    """Сводка активного прогона из реестра остановки (Этап 12)."""

    run_id: int
    sync_task_id: int
    task_name: str
    dry_run: bool
    user: str
    started_at: str | None = None
    stop_requested: bool = False


class SyncRunResponse(BaseModel):
    """Запись журнала прогонов синхронизации (P6.10, P6.12)."""

    id: int
    sync_task_id: int
    task_name: str
    mode: SyncMode
    dry_run: bool = False
    started_at: str | None = None
    finished_at: str | None = None
    status: Literal["running", "ok", "error", "dry_run", "stopped"] = "running"
    message: str | None = None
    stats: dict[str, Any] = Field(default_factory=dict)
    duration_ms: int | None = None


class SyncDetailResponse(BaseModel):
    """Строка детального журнала прогона (P6.10)."""

    id: int
    sync_run_id: int
    ts: str | None = None
    level: Literal["info", "warning", "error"] = "info"
    row_key: str | None = None
    action: str | None = None
    message: str | None = None


class SyncDetailsPage(BaseModel):
    """Страница детального журнала с общим числом строк и статистикой действий."""

    items: list[SyncDetailResponse] = Field(default_factory=list)
    total: int = 0
    counts: dict[str, int] = Field(default_factory=dict)


class SyncCompareRequest(BaseModel):
    """Разовое сравнение структур до сохранения задачи (мастер синхронизации)."""

    source: SyncEndpoint
    target: SyncEndpoint
    mode: SyncMode = "upsert"
    key_columns: list[str] = Field(default_factory=list, max_length=20)
    column_map: dict[str, str] = Field(default_factory=dict)
    auto_add_columns: bool = True
    create_target_table: bool = Field(
        default=False,
        description="Таблицы приемника нет: она будет создана при синхронизации",
    )


class SyncBatchEndpoint(BaseModel):
    """Точка пакетной синхронизации: таблицу приемника можно не указывать -
    тогда она подбирается автоматически по совпадению имени базы и таблицы."""

    connection_id: int = Field(ge=1)
    database: str | None = Field(default=None, max_length=200)
    table: str | None = Field(default=None, max_length=300)


class SyncBatchPair(BaseModel):
    """Пара источник -> приемник для пакетного создания задач."""

    source: SyncEndpoint
    target: SyncBatchEndpoint


class SyncTaskBatchCreate(BaseModel):
    """Пакетное создание задач синхронизации по нескольким таблицам.

    Для каждой пары создается отдельная задача: ключи берутся из первичного
    ключа источника, карта колонок строится автоматически по именам.
    """

    name_prefix: str = Field(min_length=1, max_length=150)
    pairs: list[SyncBatchPair] = Field(min_length=1, max_length=100)
    mode: SyncMode = "upsert"
    auto_add_columns: bool = True
    options: SyncTaskOptions = Field(default_factory=SyncTaskOptions)
    enabled: bool = True
    run: bool = False


class DatabaseSyncEndpoint(BaseModel):
    """Сторона синхронизации баз: подключение и база данных (P6.15)."""

    connection_id: int = Field(ge=1)
    database: str | None = Field(default=None, max_length=200)


DatabaseSyncTableMode = Literal["all", "selected", "except_blocked"]

# Режимы выбора таблиц для синхронизации баз (задача 21):
# all            - все таблицы источника (поведение P6.15 по умолчанию);
# selected       - только таблицы из списка tables;
# except_blocked - все таблицы, кроме заблокированных (с замечаниями issues).
DATABASE_SYNC_TABLE_MODES: tuple[str, ...] = ("all", "selected", "except_blocked")


class DatabaseSyncTableSelection(BaseModel):
    """Выбор таблиц для синхронизации баз (задача 21).

    Имена таблиц сопоставляются с источником без учета регистра. Для режима
    selected список tables должен быть непустым; в остальных режимах он
    игнорируется. Список можно увидеть в плане синхронизации и отметить
    таблицы галочками в панели «Синхронизация баз целиком».
    """

    mode: DatabaseSyncTableMode = "all"
    tables: list[str] = Field(
        default_factory=list,
        max_length=500,
        description="Имена таблиц для режима selected (до 500 штук)",
    )

    @model_validator(mode="after")
    def _check_tables(self) -> DatabaseSyncTableSelection:
        if self.mode == "selected" and not [name for name in self.tables if name.strip()]:
            raise ValueError(
                "table_selection.tables: укажите хотя бы одну таблицу "
                "для режима «выбранные»"
            )
        for name in self.tables:
            if not name.strip() or len(name) > 300:
                raise ValueError(
                    "table_selection.tables: пустые имена таблиц не допускаются, "
                    "длина имени - до 300 символов"
                )
        return self


class DatabaseSyncPlanRequest(BaseModel):
    """Запрос плана синхронизации баз: сравнение списков таблиц (P6.15)."""

    source: DatabaseSyncEndpoint
    target: DatabaseSyncEndpoint
    mode: SyncMode = "upsert"
    auto_add_columns: bool = True
    table_selection: DatabaseSyncTableSelection = Field(
        default_factory=DatabaseSyncTableSelection,
        description="Какие таблицы синхронизировать: все | выбранные | кроме заблокированных",
    )


class DatabaseSyncApplyRequest(DatabaseSyncPlanRequest):
    """Запрос применения синхронизации баз: таблицы, задачи, прогоны (P6.15)."""

    create_tasks: bool = True
    run: bool = False
    dry_run: bool = False
