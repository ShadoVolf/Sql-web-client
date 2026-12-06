"""Pydantic-схемы режима SQL-запросов и сценариев (Этап 3)."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class QueryExecuteRequest(BaseModel):
    database: str | None = None
    sql: str = Field(..., min_length=1)
    limit: int = Field(default=500, ge=1)
    timeout_ms: int = Field(default=30000, ge=100)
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
