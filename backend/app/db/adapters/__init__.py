"""Адаптеры подключений к СУБД."""

from app.db.adapters import db2 as _db2  # noqa: F401
from app.db.adapters import dbf_adapter as _dbf  # noqa: F401
from app.db.adapters import mdb_adapter as _mdb  # noqa: F401
from app.db.adapters import mssql as _mssql  # noqa: F401
from app.db.adapters import mysql as _mysql  # noqa: F401
from app.db.adapters import sqlite as _sqlite  # noqa: F401
from app.db.adapters.base import (
    AdapterError,
    ColumnInfo,
    ConnectionAdapter,
    ConnectionConfig,
    ConnectionFailedError,
    ExecuteResult,
    IndexInfo,
    QueryExecutionError,
    QueryResult,
    ReadOnlyViolationError,
    TableInfo,
    TestConnectionResult,
    UnsupportedDriverError,
    create_adapter,
    get_adapter_class,
    list_supported_kinds,
    register_adapter,
)

__all__ = [
    "AdapterError",
    "ColumnInfo",
    "ConnectionAdapter",
    "ConnectionConfig",
    "ConnectionFailedError",
    "ExecuteResult",
    "IndexInfo",
    "QueryExecutionError",
    "QueryResult",
    "ReadOnlyViolationError",
    "TableInfo",
    "TestConnectionResult",
    "UnsupportedDriverError",
    "create_adapter",
    "get_adapter_class",
    "list_supported_kinds",
    "register_adapter",
]
