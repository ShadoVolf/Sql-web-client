"""REST API чтения таблиц: пагинация, сортировка, фильтры, поиск (P2.1)."""

from __future__ import annotations

import asyncio
from dataclasses import asdict

from fastapi import APIRouter, Query, Request

from app.models.connections import ColumnItemResponse, IndexItemResponse
from app.models.tables import (
    SortSpec,
    TableChangeRequest,
    TableChangeResponse,
    TableReadRequest,
    TableRowsResponse,
    TableStructureResponse,
)
from app.services.connections import get_connection_config
from app.services.metrics import measure_access
from app.services.pool import ConnectionPoolManager
from app.services.tables import apply_changes, describe_table, read_table

router = APIRouter(prefix="/api/connections", tags=["tables"])


def _get_pool_manager(request: Request) -> ConnectionPoolManager:
    mgr = getattr(request.app.state, "pool_manager", None)
    if mgr is None:
        mgr = ConnectionPoolManager()
        request.app.state.pool_manager = mgr
    return mgr


def _to_response(page: object) -> TableRowsResponse:
    return TableRowsResponse(
        table=page.table,
        database=page.database,
        columns=[ColumnItemResponse(**asdict(column)) for column in page.columns],
        primary_key=list(page.primary_key),
        rows=page.rows,
        total=page.total,
        page=page.page,
        page_size=page.page_size,
        duration_ms=page.duration_ms,
    )


def _read(request: Request, connection_id: int, payload: TableReadRequest) -> TableRowsResponse:
    pool_mgr = _get_pool_manager(request)

    def _run() -> TableRowsResponse:
        config = get_connection_config(connection_id)
        with measure_access(connection_id, "read_table"):
            with pool_mgr.checkout(connection_id, config) as db:
                page = read_table(
                    db,
                    kind=config.kind,
                    table=payload.table,
                    database=payload.database,
                    page=payload.page,
                    page_size=payload.page_size,
                    sorts=payload.sort,
                    filters=payload.filters,
                    search=payload.search,
                )
        return _to_response(page)

    return _run()


@router.post("/{connection_id}/rows", response_model=TableRowsResponse)
async def api_read_rows(
    connection_id: int,
    payload: TableReadRequest,
    request: Request,
) -> TableRowsResponse:
    return await asyncio.to_thread(_read, request, connection_id, payload)


@router.get("/{connection_id}/rows", response_model=TableRowsResponse)
async def api_read_rows_get(
    connection_id: int,
    request: Request,
    table: str = Query(..., min_length=1),
    database: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=500),
    search: str = Query(default=""),
    sort: str | None = Query(default=None, description="column:asc или column:desc"),
) -> TableRowsResponse:
    sorts: list[SortSpec] = []
    if sort:
        column, _, direction = sort.partition(":")
        sorts.append(SortSpec(column=column, direction="desc" if direction == "desc" else "asc"))
    payload = TableReadRequest(
        database=database,
        table=table,
        page=page,
        page_size=page_size,
        sort=sorts,
        filters=[],
        search=search,
    )
    return await asyncio.to_thread(_read, request, connection_id, payload)


@router.post("/{connection_id}/changes", response_model=TableChangeResponse)
async def api_apply_changes(
    connection_id: int,
    payload: TableChangeRequest,
    request: Request,
) -> TableChangeResponse:
    def _run() -> TableChangeResponse:
        pool_mgr = _get_pool_manager(request)
        config = get_connection_config(connection_id)
        with measure_access(connection_id, "change_table"):
            with pool_mgr.checkout(connection_id, config) as db:
                result = apply_changes(
                    db,
                    kind=config.kind,
                    table=payload.table,
                    database=payload.database,
                    updates=payload.updates,
                    inserts=payload.inserts,
                    deletes=payload.deletes,
                )
        return TableChangeResponse(
            table=result.table,
            updated=result.updated,
            inserted=result.inserted,
            deleted=result.deleted,
            duration_ms=result.duration_ms,
        )

    return await asyncio.to_thread(_run)


@router.get("/{connection_id}/structure", response_model=TableStructureResponse)
async def api_table_structure(
    connection_id: int,
    request: Request,
    table: str = Query(..., min_length=1),
    database: str | None = Query(default=None),
) -> TableStructureResponse:
    def _run() -> TableStructureResponse:
        pool_mgr = _get_pool_manager(request)
        config = get_connection_config(connection_id)
        with measure_access(connection_id, "table_structure"):
            with pool_mgr.checkout(connection_id, config) as db:
                info = describe_table(
                    db,
                    kind=config.kind,
                    table=table,
                    database=database,
                )
        return TableStructureResponse(
            table=info.table,
            database=info.database,
            schema_name=info.schema,
            columns=[ColumnItemResponse(**asdict(column)) for column in info.columns],
            primary_key=list(info.primary_key),
            indexes=[IndexItemResponse(**asdict(index)) for index in info.indexes],
            ddl=info.ddl,
        )

    return await asyncio.to_thread(_run)
