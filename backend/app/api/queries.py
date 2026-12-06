"""REST API режима SQL-запросов и сценариев (Этап 3)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict

from fastapi import APIRouter, Request

from app.models.queries import (
    ActiveQueryInfo,
    QueryCancelResponse,
    QueryExecuteRequest,
    QueryExecuteResponse,
)
from app.services.audit import format_object_name, log_error, log_operation, resolve_request_user
from app.services.connections import get_connection_config
from app.services.metrics import measure_access
from app.services.pool import ConnectionPoolManager
from app.services.queries import execute_query

router = APIRouter(tags=["queries"])


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


@router.post(
    "/api/connections/{connection_id}/query",
    response_model=QueryExecuteResponse,
)
async def api_execute_query(
    connection_id: int,
    payload: QueryExecuteRequest,
    request: Request,
) -> QueryExecuteResponse:
    actor = resolve_request_user(request)
    pool_mgr = _get_pool_manager(request)

    def _run() -> QueryExecuteResponse:
        try:
            config = get_connection_config(connection_id)
            if payload.database:
                config.database = payload.database
            with measure_access(connection_id, "query_execute"):
                executed = execute_query(
                    pool_manager=pool_mgr,
                    connection_id=connection_id,
                    config=config,
                    sql=payload.sql,
                    limit=payload.limit,
                    timeout_ms=payload.timeout_ms,
                    query_id=payload.query_id,
                )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="query_execute",
                object_name=format_object_name("sql", payload.database),
                details={"query_id": executed.query_id, "kind": executed.kind},
                rows_affected=executed.row_count,
                duration_ms=executed.duration_ms,
            )
            return QueryExecuteResponse(**asdict(executed))
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="queries.execute",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"sql_preview": payload.sql[:200]},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post("/api/queries/{query_id}/cancel", response_model=QueryCancelResponse)
async def api_cancel_query(query_id: str, request: Request) -> QueryCancelResponse:
    pool_mgr = _get_pool_manager(request)
    cancelled = await asyncio.to_thread(pool_mgr.cancel_query, query_id)
    return QueryCancelResponse(query_id=query_id, cancelled=cancelled)


@router.get("/api/queries/active", response_model=list[ActiveQueryInfo])
async def api_list_active_queries(request: Request) -> list[ActiveQueryInfo]:
    pool_mgr = _get_pool_manager(request)
    items = pool_mgr.list_active_queries()
    return [ActiveQueryInfo(**item) for item in items]
