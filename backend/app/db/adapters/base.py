"""Единый интерфейс ConnectionAdapter, модели данных и реестр адаптеров СУБД (P1.1)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, ClassVar

from app.core.errors import AppError


class AdapterError(AppError):
    """Базовая ошибка работы адаптера СУБД."""

    def __init__(
        self,
        message: str,
        code: str = "adapter_error",
        http_status: int = 400,
    ) -> None:
        super().__init__(code=code, message=message, http_status=http_status)


class ConnectionFailedError(AdapterError):
    """Ошибка установки или поддержания соединения с СУБД."""

    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="connection_failed", http_status=502)


class QueryExecutionError(AdapterError):
    """Ошибка выполнения SQL-запроса или сценария."""

    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="query_execution_error", http_status=400)


class ReadOnlyViolationError(AdapterError):
    """Попытка изменения данных в подключении с флагом read_only."""

    def __init__(self, message: str = "Подключение открыто в режиме только для чтения") -> None:
        super().__init__(message=message, code="read_only_violation", http_status=403)


class UnsupportedDriverError(AdapterError):
    """Неподдерживаемый тип источника или отсутствующий драйвер СУБД."""

    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="unsupported_driver", http_status=501)


@dataclass(slots=True)
class ConnectionConfig:
    """Параметры подключения к источнику данных."""

    kind: str
    host: str = ""
    port: int | None = None
    database: str = ""
    username: str = ""
    password: str = ""
    file_path: str = ""
    params: dict[str, Any] = field(default_factory=dict)
    read_only: bool = False
    connect_timeout: float = 10.0
    query_timeout: float = 30.0


@dataclass(slots=True)
class TableInfo:
    """Описание таблицы или представления в БД."""

    name: str
    schema: str | None = None
    table_type: str = "table"


@dataclass(slots=True)
class ColumnInfo:
    """Описание колонки таблицы."""

    name: str
    data_type: str
    nullable: bool = True
    primary_key: bool = False
    default: str | None = None
    max_length: int | None = None


@dataclass(slots=True)
class IndexInfo:
    """Описание индекса таблицы."""

    name: str
    columns: list[str]
    unique: bool = False
    primary: bool = False


@dataclass(slots=True)
class QueryResult:
    """Результат выборки SELECT."""

    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    duration_ms: int
    truncated: bool = False


@dataclass(slots=True)
class ExecuteResult:
    """Результат изменяющего запроса."""

    row_count: int
    duration_ms: int
    message: str = ""


@dataclass(slots=True)
class TestConnectionResult:
    """Результат проверки доступности источника данных."""

    __test__ = False

    ok: bool
    latency_ms: int
    server_version: str | None = None
    error: str | None = None


class ConnectionAdapter(ABC):
    """Базовый контракт для всех адаптеров СУБД и файловых источников."""

    kind: ClassVar[str] = ""

    def __init__(self, config: ConnectionConfig) -> None:
        self.config = config
        self._in_transaction = False

    def __enter__(self) -> ConnectionAdapter:
        self.connect()
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()

    @property
    def is_connected(self) -> bool:
        """Возвращает True, если физическое соединение активно."""
        return False

    @abstractmethod
    def connect(self) -> None:
        """Открывает соединение с источником данных."""

    @abstractmethod
    def close(self) -> None:
        """Закрывает соединение и освобождает ресурсы."""

    @abstractmethod
    def ping(self) -> bool:
        """Быстрая проверка активности соединения (pre_ping)."""

    @abstractmethod
    def test_connection(self) -> TestConnectionResult:
        """Тестирует подключение, измеряет задержку и версию сервера."""

    @abstractmethod
    def list_databases(self) -> list[str]:
        """Возвращает список доступных баз данных или схем."""

    @abstractmethod
    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        """Возвращает список таблиц и представлений."""

    @abstractmethod
    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        """Возвращает колонки указанной таблицы."""

    @abstractmethod
    def get_indexes(self, table: str, database: str | None = None) -> list[IndexInfo]:
        """Возвращает индексы указанной таблицы."""

    @abstractmethod
    def select(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        limit: int | None = None,
        timeout_ms: int | None = None,
    ) -> QueryResult:
        """Выполняет запрос выборки и возвращает строки результата."""

    @abstractmethod
    def execute(
        self,
        sql: str,
        params: Sequence[Any] | dict[str, Any] | None = None,
        timeout_ms: int | None = None,
    ) -> ExecuteResult:
        """Выполняет изменяющий SQL-оператор (INSERT/UPDATE/DELETE/DDL)."""

    @abstractmethod
    def execute_script(
        self,
        script: str,
        timeout_ms: int | None = None,
    ) -> list[ExecuteResult]:
        """Выполняет SQL-сценарий из нескольких операторов."""

    @abstractmethod
    def begin(self) -> None:
        """Явно начинает транзакцию."""

    @abstractmethod
    def commit(self) -> None:
        """Фиксирует текущую транзакцию."""

    @abstractmethod
    def rollback(self) -> None:
        """Откатывает текущую транзакцию."""

    def cancel(self) -> bool:
        """Отменяет выполняющийся запрос, если драйвер поддерживает отмену."""
        return False

    def _ensure_writable(self) -> None:
        if self.config.read_only:
            raise ReadOnlyViolationError()


_ADAPTER_REGISTRY: dict[str, type[ConnectionAdapter]] = {}


def register_adapter(kind: str, adapter_cls: type[ConnectionAdapter]) -> None:
    """Регистрирует класс адаптера по строковому идентификатору СУБД."""
    _ADAPTER_REGISTRY[kind.lower()] = adapter_cls


def get_adapter_class(kind: str) -> type[ConnectionAdapter]:
    """Возвращает класс адаптера или бросает UnsupportedDriverError."""
    key = kind.lower()
    if key not in _ADAPTER_REGISTRY:
        raise UnsupportedDriverError(f"Неподдерживаемый тип источника данных: {kind}")
    return _ADAPTER_REGISTRY[key]


def create_adapter(config: ConnectionConfig) -> ConnectionAdapter:
    """Создает экземпляр адаптера по конфигурации подключения."""
    adapter_cls = get_adapter_class(config.kind)
    return adapter_cls(config)


def list_supported_kinds() -> list[str]:
    """Возвращает отсортированный список зарегистрированных типов СУБД."""
    return sorted(_ADAPTER_REGISTRY.keys())
