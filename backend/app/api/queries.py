"""REST API режима SQL-запросов, сценариев, отмены и истории (Этап 3)."""

from __future__ import annotations

import asyncio
import re
from dataclasses import asdict
from time import monotonic

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from app.api.deps import require_viewer, visible_connection
from app.core.errors import AppError
from app.models.queries import (
    ActiveQueryInfo,
    QueryCancelResponse,
    QueryExecuteRequest,
    QueryExecuteResponse,
    QueryExplainRequest,
    QueryExplainResponse,
    QueryHistoryItem,
    QueryLimitsResponse,
    QueryRerunRequest,
    QueryRerunResponse,
    QueryResultExportRequest,
    ScriptExecuteRequest,
    ScriptExecuteResponse,
    ScriptStatementResult,
)
from app.services.audit import format_object_name, log_error, log_operation, resolve_request_user
from app.services.connections import get_connection_config
from app.services.explain import explain_query
from app.services.export import export_rows_to_csv, export_rows_to_xlsx
from app.services.metrics import measure_access
from app.services.permissions import ensure_sql_allowed, resolve_request_role
from app.services.pool import ConnectionPoolManager
from app.services.queries import execute_query, execute_script, split_script_statements
from app.services.query_history import (
    get_query_history_entry,
    list_query_history,
    record_query_history,
)
from app.services.query_safety import (
    ensure_where_safety,
    get_query_limits,
    validate_query_limits,
)

router = APIRouter(tags=["queries"])


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


def _execute_query_sync(
    pool_mgr: ConnectionPoolManager,
    connection_id: int,
    payload: QueryExecuteRequest,
    actor: str,
    role: str,
) -> QueryExecuteResponse:
    started = monotonic()
    try:
        effective_limit, effective_timeout = validate_query_limits(
            payload.limit, payload.timeout_ms
        )
        ensure_sql_allowed(role, payload.sql, allow_multiple=False)
        statements = split_script_statements(payload.sql)
        warning = ensure_where_safety(statements, confirm_no_where=payload.confirm_no_where)
        config = get_connection_config(connection_id)
        if payload.database:
            config.database = payload.database
        with measure_access(connection_id, "query_execute"):
            executed = execute_query(
                pool_manager=pool_mgr,
                connection_id=connection_id,
                config=config,
                sql=payload.sql,
                limit=effective_limit,
                timeout_ms=effective_timeout,
                query_id=payload.query_id,
                warning=warning,
            )
        record_query_history(
            user=actor,
            connection_id=connection_id,
            sql_text=payload.sql,
            duration_ms=executed.duration_ms,
            row_count=executed.row_count,
            status=executed.status,
        )
        if executed.status == "ok":
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="query_execute",
                object_name=format_object_name("sql", payload.database),
                details={
                    "query_id": executed.query_id,
                    "kind": executed.kind,
                    "warning": executed.warning,
                },
                rows_affected=executed.row_count,
                duration_ms=executed.duration_ms,
            )
        return QueryExecuteResponse(**asdict(executed))
    except Exception as exc:
        if getattr(exc, "code", None) == "missing_where_confirmation":
            raise
        duration_ms = int((monotonic() - started) * 1000)
        record_query_history(
            user=actor,
            connection_id=connection_id,
            sql_text=payload.sql,
            duration_ms=duration_ms,
            row_count=0,
            status="error",
        )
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


def _execute_script_sync(
    pool_mgr: ConnectionPoolManager,
    connection_id: int,
    payload: ScriptExecuteRequest,
    actor: str,
    role: str,
) -> ScriptExecuteResponse:
    started = monotonic()
    try:
        effective_limit, effective_timeout = validate_query_limits(
            payload.limit, payload.timeout_ms
        )
        ensure_sql_allowed(role, payload.sql, allow_multiple=True)
        statements = split_script_statements(payload.sql)
        warning = ensure_where_safety(statements, confirm_no_where=payload.confirm_no_where)
        config = get_connection_config(connection_id)
        if payload.database:
            config.database = payload.database
        with measure_access(connection_id, "script_execute"):
            executed = execute_script(
                pool_manager=pool_mgr,
                connection_id=connection_id,
                config=config,
                sql=payload.sql,
                limit=effective_limit,
                timeout_ms=effective_timeout,
                query_id=payload.query_id,
                stop_on_error=payload.stop_on_error,
                warning=warning,
            )
        total_rows = sum(item.row_count for item in executed.results)
        record_query_history(
            user=actor,
            connection_id=connection_id,
            sql_text=payload.sql,
            duration_ms=executed.duration_ms,
            row_count=total_rows,
            status=executed.status,
        )
        if executed.status == "ok":
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="script_execute",
                object_name=format_object_name("script", payload.database),
                details={
                    "query_id": executed.query_id,
                    "statements": executed.executed_statements,
                    "warning": executed.warning,
                },
                rows_affected=total_rows,
                duration_ms=executed.duration_ms,
            )
        return ScriptExecuteResponse(
            query_id=executed.query_id,
            status=executed.status,  # type: ignore[arg-type]
            results=[ScriptStatementResult(**asdict(item)) for item in executed.results],
            total_statements=executed.total_statements,
            executed_statements=executed.executed_statements,
            duration_ms=executed.duration_ms,
            warning=executed.warning,
        )
    except Exception as exc:
        if getattr(exc, "code", None) == "missing_where_confirmation":
            raise
        duration_ms = int((monotonic() - started) * 1000)
        record_query_history(
            user=actor,
            connection_id=connection_id,
            sql_text=payload.sql,
            duration_ms=duration_ms,
            row_count=0,
            status="error",
        )
        log_error(
            user=actor,
            connection_id=connection_id,
            source="queries.script",
            message=str(exc),
            error_code=getattr(exc, "code", None),
            exc=exc,
            context={"sql_preview": payload.sql[:200]},
        )
        raise


@router.get("/api/queries/limits", response_model=QueryLimitsResponse)
async def api_query_limits() -> QueryLimitsResponse:
    return QueryLimitsResponse(**get_query_limits())


@router.post(
    "/api/connections/{connection_id}/query",
    response_model=QueryExecuteResponse,
    dependencies=[Depends(visible_connection)],
)
async def api_execute_query(
    connection_id: int,
    payload: QueryExecuteRequest,
    request: Request,
) -> QueryExecuteResponse:
    actor = resolve_request_user(request)
    role = resolve_request_role(request)
    pool_mgr = _get_pool_manager(request)
    return await asyncio.to_thread(
        _execute_query_sync, pool_mgr, connection_id, payload, actor, role
    )


@router.post(
    "/api/connections/{connection_id}/script",
    response_model=ScriptExecuteResponse,
    dependencies=[Depends(visible_connection)],
)
async def api_execute_script(
    connection_id: int,
    payload: ScriptExecuteRequest,
    request: Request,
) -> ScriptExecuteResponse:
    actor = resolve_request_user(request)
    role = resolve_request_role(request)
    pool_mgr = _get_pool_manager(request)
    return await asyncio.to_thread(
        _execute_script_sync, pool_mgr, connection_id, payload, actor, role
    )


@router.post(
    "/api/queries/{query_id}/cancel",
    response_model=QueryCancelResponse,
    dependencies=[Depends(require_viewer)],
)
async def api_cancel_query(query_id: str, request: Request) -> QueryCancelResponse:
    pool_mgr = _get_pool_manager(request)
    cancelled = await asyncio.to_thread(pool_mgr.cancel_query, query_id)
    return QueryCancelResponse(query_id=query_id, cancelled=cancelled)


@router.get("/api/queries/active", response_model=list[ActiveQueryInfo])
async def api_list_active_queries(request: Request) -> list[ActiveQueryInfo]:
    pool_mgr = _get_pool_manager(request)
    items = pool_mgr.list_active_queries()
    return [ActiveQueryInfo(**item) for item in items]


@router.get("/api/queries/history", response_model=list[QueryHistoryItem])
async def api_list_query_history(
    connection_id: int | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int = Query(default=100, ge=1, le=500),
) -> list[QueryHistoryItem]:
    items = await asyncio.to_thread(
        list_query_history,
        connection_id=connection_id,
        status=status,
        limit=limit,
    )
    return [QueryHistoryItem(**item) for item in items]


@router.post(
    "/api/queries/history/{history_id}/rerun",
    response_model=QueryRerunResponse,
    dependencies=[Depends(require_viewer)],
)
async def api_rerun_query_history(
    history_id: int,
    request: Request,
    payload: QueryRerunRequest | None = None,
) -> QueryRerunResponse:
    actor = resolve_request_user(request)
    role = resolve_request_role(request)
    pool_mgr = _get_pool_manager(request)
    opts = payload or QueryRerunRequest()

    def _run() -> QueryRerunResponse:
        entry = get_query_history_entry(history_id)
        conn_id = entry.get("connection_id")
        if conn_id is None:
            raise AppError(
                code="connection_missing",
                message="Подключение для этой записи истории уже удалено",
                http_status=400,
            )
        sql_text = str(entry["sql_text"])
        statements = split_script_statements(sql_text)
        if len(statements) > 1:
            res_script = _execute_script_sync(
                pool_mgr,
                int(conn_id),
                ScriptExecuteRequest(
                    sql=sql_text,
                    limit=opts.limit,
                    timeout_ms=opts.timeout_ms,
                    confirm_no_where=opts.confirm_no_where,
                ),
                actor,
                role,
            )
            return QueryRerunResponse(mode="script", script=res_script)

        res_query = _execute_query_sync(
            pool_mgr,
            int(conn_id),
            QueryExecuteRequest(
                sql=sql_text,
                limit=opts.limit,
                timeout_ms=opts.timeout_ms,
                confirm_no_where=opts.confirm_no_where,
            ),
            actor,
            role,
        )
        return QueryRerunResponse(mode="query", query=res_query)

    return await asyncio.to_thread(_run)


@router.post(
    "/api/connections/{connection_id}/explain",
    response_model=QueryExplainResponse,
    dependencies=[Depends(visible_connection)],
)
async def api_explain_query(
    connection_id: int,
    payload: QueryExplainRequest,
    request: Request,
) -> QueryExplainResponse:
    actor = resolve_request_user(request)
    role = resolve_request_role(request)
    pool_mgr = _get_pool_manager(request)

    def _run() -> QueryExplainResponse:
        try:
            _, effective_timeout = validate_query_limits(None, payload.timeout_ms)
            ensure_sql_allowed(role, payload.sql, allow_multiple=False)
            config = get_connection_config(connection_id)
            if payload.database:
                config.database = payload.database
            with measure_access(connection_id, "query_explain"):
                with pool_mgr.checkout(connection_id, config) as db:
                    res = explain_query(
                        db,
                        kind=config.kind,
                        sql=payload.sql,
                        timeout_ms=effective_timeout,
                    )
            log_operation(
                user=actor,
                connection_id=connection_id,
                action="query_explain",
                object_name=format_object_name("explain", payload.database),
                rows_affected=res.row_count,
                duration_ms=res.duration_ms,
            )
            return QueryExplainResponse(**asdict(res))
        except Exception as exc:
            log_error(
                user=actor,
                connection_id=connection_id,
                source="queries.explain",
                message=str(exc),
                error_code=getattr(exc, "code", None),
                exc=exc,
                context={"sql_preview": payload.sql[:200]},
            )
            raise

    return await asyncio.to_thread(_run)


@router.post("/api/queries/export")
async def api_export_query_result(
    payload: QueryResultExportRequest,
    request: Request,
) -> Response:
    if not payload.columns:
        raise AppError(
            code="empty_export",
            message="Нет колонок для экспорта результата",
            http_status=400,
        )
    actor = resolve_request_user(request)
    started = monotonic()

    def _build() -> tuple[bytes, str, str]:
        safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", payload.filename).strip("_") or "query_result"
        if payload.format == "xlsx":
            data = export_rows_to_xlsx(payload.columns, payload.rows)
            media = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
            ext = "xlsx"
        else:
            data = export_rows_to_csv(payload.columns, payload.rows)
            media = "text/csv; charset=utf-8"
            ext = "csv"
        return data, media, f"{safe_name}.{ext}"

    content, media_type, out_filename = await asyncio.to_thread(_build)
    duration_ms = int((monotonic() - started) * 1000)
    log_operation(
        user=actor,
        connection_id=payload.connection_id,
        action=f"query_export_{payload.format}",
        object_name=out_filename,
        rows_affected=len(payload.rows),
        duration_ms=duration_ms,
    )
    return Response(
        content=content,
        media_type=media_type,
        headers={"Content-Disposition": f'attachment; filename="{out_filename}"'},
    )
