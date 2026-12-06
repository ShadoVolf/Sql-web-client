"""Pydantic-схемы API просмотра и изменения таблиц (этап 2)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models.connections import ColumnItemResponse, IndexItemResponse

FilterOp = Literal[
    "eq",
    "neq",
    "gt",
    "gte",
    "lt",
    "lte",
    "contains",
    "starts",
    "isnull",
    "notnull",
]


class ColumnFilter(BaseModel):
    column: str = Field(..., min_length=1, max_length=128)
    op: FilterOp
    value: Any = None


class SortSpec(BaseModel):
    column: str = Field(..., min_length=1, max_length=128)
    direction: Literal["asc", "desc"] = "asc"


class TableReadRequest(BaseModel):
    database: str | None = None
    table: str = Field(..., min_length=1, max_length=256)
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=500)
    sort: list[SortSpec] = Field(default_factory=list)
    filters: list[ColumnFilter] = Field(default_factory=list)
    search: str = ""


class TableRowsResponse(BaseModel):
    table: str
    database: str | None = None
    columns: list[ColumnItemResponse]
    primary_key: list[str] = Field(default_factory=list)
    rows: list[dict[str, Any]]
    total: int
    page: int
    page_size: int
    duration_ms: int


class RowUpdate(BaseModel):
    key: dict[str, Any]
    values: dict[str, Any]


class RowInsert(BaseModel):
    values: dict[str, Any] = Field(default_factory=dict)


class RowDelete(BaseModel):
    key: dict[str, Any]


class TableChangeRequest(BaseModel):
    database: str | None = None
    table: str = Field(..., min_length=1, max_length=256)
    updates: list[RowUpdate] = Field(default_factory=list)
    inserts: list[RowInsert] = Field(default_factory=list)
    deletes: list[RowDelete] = Field(default_factory=list)


class TableChangeResponse(BaseModel):
    table: str
    updated: int
    inserted: int
    deleted: int
    duration_ms: int


class TableStructureResponse(BaseModel):
    table: str
    database: str | None = None
    schema_name: str | None = None
    columns: list[ColumnItemResponse]
    primary_key: list[str] = Field(default_factory=list)
    indexes: list[IndexItemResponse] = Field(default_factory=list)
    ddl: str


class TableExportRequest(BaseModel):
    database: str | None = None
    table: str = Field(..., min_length=1, max_length=256)
    sort: list[SortSpec] = Field(default_factory=list)
    filters: list[ColumnFilter] = Field(default_factory=list)
    search: str = ""
    max_rows: int = Field(default=50000, ge=1, le=200000)
