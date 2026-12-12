"""Pydantic-схемы REST API подключений и дерева метаданных (P1.10)."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class ConnectionCreate(BaseModel):
    # Пустое имя допустимо только для dbf: генерируется по имени файла
    # с числовым индексом при дубликате (Этап 15); остальным видам сервис
    # отвечает invalid_connection_name.
    name: str = Field(default="", max_length=120)
    kind: str = Field(..., min_length=1, max_length=20)
    params: dict[str, Any] = Field(default_factory=dict)
    password: str = ""
    read_only: bool = False
    min_role: str = Field(default="viewer", pattern="^(admin|editor|viewer)$")


class ConnectionUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    kind: str | None = Field(default=None, min_length=1, max_length=20)
    params: dict[str, Any] | None = None
    password: str | None = None
    read_only: bool | None = None
    min_role: str | None = Field(default=None, pattern="^(admin|editor|viewer)$")


class ConnectionTestPayload(BaseModel):
    kind: str = Field(..., min_length=1, max_length=20)
    params: dict[str, Any] = Field(default_factory=dict)
    password: str = ""
    read_only: bool = False


class ServerStatusInfo(BaseModel):
    checked_at: str
    status: str
    latency_ms: int | None = None
    error: str | None = None


class ConnectionResponse(BaseModel):
    id: int
    name: str
    kind: str
    params: dict[str, Any]
    has_password: bool
    read_only: bool
    min_role: str = "viewer"
    created_at: str
    updated_at: str
    latest_status: ServerStatusInfo | None = None


class TestConnectionResponse(BaseModel):
    ok: bool
    latency_ms: int
    server_version: str | None = None
    error: str | None = None


class ConnectionDeleteResponse(BaseModel):
    """Итог удаления подключения; file_* - загруженный на сервер файл (Этап 17)."""

    id: int
    name: str
    kind: str
    file_path: str | None = None
    file_deleted: bool = False
    freed_bytes: int = 0


class TableItemResponse(BaseModel):
    name: str
    schema: str | None = None
    table_type: str = "table"


class ColumnItemResponse(BaseModel):
    name: str
    data_type: str
    nullable: bool = True
    primary_key: bool = False
    default: str | None = None
    max_length: int | None = None


class IndexItemResponse(BaseModel):
    name: str
    columns: list[str]
    unique: bool = False
    primary: bool = False


class TableMetadataResponse(BaseModel):
    table: str
    database: str | None = None
    columns: list[ColumnItemResponse]
    indexes: list[IndexItemResponse]


class TableTreeNode(BaseModel):
    name: str
    schema: str | None = None
    table_type: str = "table"
    columns: list[ColumnItemResponse] = Field(default_factory=list)


class DatabaseTreeNode(BaseModel):
    database: str
    tables: list[TableTreeNode] = Field(default_factory=list)
    # текст ошибки, если база недоступна логину (дерево строится по остальным)
    error: str | None = None


class ConnectionTreeResponse(BaseModel):
    connection_id: int
    databases: list[DatabaseTreeNode] = Field(default_factory=list)
