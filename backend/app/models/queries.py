"""Pydantic-схемы режима SQL-запросов и сценариев (Этап 3)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class QueryLimitsResponse(BaseModel):
    default_limit: int
    max_rows: int
    default_timeout_ms: int
    max_timeout_ms: int


class QueryExecuteRequest(BaseModel):
    database: str | None = None
    sql: str = Field(..., min_length=1)
    limit: int | None = Field(default=None, ge=1)
    timeout_ms: int | None = Field(default=None, ge=100)
    query_id: str | None = Field(default=None, max_length=64)
    confirm_no_where: bool = False


class QueryExecuteResponse(BaseModel):
    query_id: str
    status: Literal["ok", "cancelled"] = "ok"
    kind: Literal["select", "execute"]
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    duration_ms: int = 0
    message: str = ""
    warning: str | None = None


class QueryCancelResponse(BaseModel):
    query_id: str
    cancelled: bool


class ActiveQueryInfo(BaseModel):
    query_id: str
    connection_id: int
    elapsed_ms: int
    timeout_ms: int
    sql_preview: str


class ScriptExecuteRequest(BaseModel):
    database: str | None = None
    sql: str = Field(..., min_length=1)
    limit: int | None = Field(default=None, ge=1)
    timeout_ms: int | None = Field(default=None, ge=100)
    query_id: str | None = Field(default=None, max_length=64)
    stop_on_error: bool = True
    confirm_no_where: bool = False


class ScriptStatementResult(BaseModel):
    statement_index: int
    sql: str
    status: Literal["ok", "error"] = "ok"
    kind: Literal["select", "execute"]
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    duration_ms: int = 0
    message: str = ""
    error: str | None = None


class ScriptExecuteResponse(BaseModel):
    query_id: str
    status: Literal["ok", "cancelled"] = "ok"
    results: list[ScriptStatementResult] = Field(default_factory=list)
    total_statements: int = 0
    executed_statements: int = 0
    duration_ms: int = 0
    warning: str | None = None


class QueryHistoryItem(BaseModel):
    id: int
    ts: str
    user: str | None = None
    connection_id: int | None = None
    connection_name: str | None = None
    sql_text: str
    duration_ms: int | None = None
    row_count: int | None = None
    status: Literal["ok", "error", "cancelled"]


class QueryRerunRequest(BaseModel):
    limit: int | None = Field(default=None, ge=1)
    timeout_ms: int | None = Field(default=None, ge=100)
    confirm_no_where: bool = False


class QueryRerunResponse(BaseModel):
    mode: Literal["query", "script"]
    query: QueryExecuteResponse | None = None
    script: ScriptExecuteResponse | None = None


class QueryExplainRequest(BaseModel):
    database: str | None = None
    sql: str = Field(..., min_length=1)
    timeout_ms: int | None = Field(default=None, ge=100)


class QueryExplainResponse(BaseModel):
    dialect: str
    columns: list[str]
    rows: list[list[Any]]
    row_count: int
    duration_ms: int


class QueryResultExportRequest(BaseModel):
    format: Literal["csv", "xlsx"] = "csv"
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)
    filename: str = Field(default="query_result", max_length=120)
    connection_id: int | None = None
