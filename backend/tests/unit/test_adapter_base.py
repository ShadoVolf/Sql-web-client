"""Проверка базового контракта ConnectionAdapter и реестра адаптеров (P1.1)."""

import pytest

from app.db.adapters.base import (
    ColumnInfo,
    ConnectionAdapter,
    ConnectionConfig,
    ExecuteResult,
    IndexInfo,
    QueryResult,
    ReadOnlyViolationError,
    TableInfo,
    TestConnectionResult,
    UnsupportedDriverError,
    create_adapter,
    list_supported_kinds,
    register_adapter,
)


class DummyAdapter(ConnectionAdapter):
    kind = "dummy"

    def __init__(self, config: ConnectionConfig) -> None:
        super().__init__(config)
        self.connected = False

    @property
    def is_connected(self) -> bool:
        return self.connected

    def connect(self) -> None:
        self.connected = True

    def close(self) -> None:
        self.connected = False

    def ping(self) -> bool:
        return self.connected

    def test_connection(self) -> TestConnectionResult:
        return TestConnectionResult(ok=True, latency_ms=1, server_version="1.0")

    def list_databases(self) -> list[str]:
        return ["main"]

    def list_tables(self, database: str | None = None) -> list[TableInfo]:
        return [TableInfo(name="t1")]

    def list_columns(self, table: str, database: str | None = None) -> list[ColumnInfo]:
        return [ColumnInfo(name="id", data_type="INT", nullable=False, primary_key=True)]

    def get_indexes(self, table: str, database: str | None = None) -> list[IndexInfo]:
        return [IndexInfo(name="pk", columns=["id"], unique=True, primary=True)]

    def select(self, sql, params=None, limit=None, timeout_ms=None) -> QueryResult:
        return QueryResult(columns=["id"], rows=[[1]], row_count=1, duration_ms=1)

    def execute(self, sql, params=None, timeout_ms=None) -> ExecuteResult:
        self._ensure_writable()
        return ExecuteResult(row_count=1, duration_ms=1)

    def execute_script(self, script, timeout_ms=None) -> list[ExecuteResult]:
        self._ensure_writable()
        return [ExecuteResult(row_count=0, duration_ms=1)]

    def begin(self) -> None:
        self._in_transaction = True

    def commit(self) -> None:
        self._in_transaction = False

    def rollback(self) -> None:
        self._in_transaction = False


def test_registry_and_context_manager() -> None:
    register_adapter("dummy", DummyAdapter)
    assert "dummy" in list_supported_kinds()

    adapter = create_adapter(ConnectionConfig(kind="DUMMY"))
    assert isinstance(adapter, DummyAdapter)
    with adapter as conn:
        assert conn.is_connected is True
        assert conn.ping() is True
    assert adapter.is_connected is False


def test_unknown_kind_raises_unsupported_driver() -> None:
    with pytest.raises(UnsupportedDriverError):
        create_adapter(ConnectionConfig(kind="unknown_db"))


def test_read_only_prevents_execute() -> None:
    adapter = DummyAdapter(ConnectionConfig(kind="dummy", read_only=True))
    with pytest.raises(ReadOnlyViolationError):
        adapter.execute("DELETE FROM t1")
