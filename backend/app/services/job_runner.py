"""Выполнение заданий планировщика: защита от параллельного запуска, запуск, журнал (P5.3)."""

from __future__ import annotations

import asyncio
import json
import logging
from time import monotonic
from typing import Any

from app.core.errors import AppError
from app.db.service_db import open_service_db, service_db_session
from app.services.connections import get_connection_config
from app.services.jobs import JobRecord, get_job
from app.services.queries import execute_query, execute_script

logger = logging.getLogger(__name__)

_VALID_RUN_STATUSES = ("running", "ok", "error", "cancelled")


def try_start_job_run(job_id: int, db_path: Any = None) -> int | None:
    """Атомарно регистрирует запуск задания.

    Возвращает идентификатор job_runs или None, если задание уже выполняется
    (защита от параллельного запуска одного задания, работает и между воркерами).
    """
    conn = open_service_db(db_path)
    try:
        conn.isolation_level = None  # явное управление транзакцией
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute(
                "SELECT id FROM job_runs WHERE job_id = ? AND status = 'running'",
                (job_id,),
            ).fetchone()
            if row is not None:
                conn.execute("ROLLBACK")
                return None
            cur = conn.execute(
                "INSERT INTO job_runs (job_id, status) VALUES (?, 'running')",
                (job_id,),
            )
            run_id = int(cur.lastrowid)
            conn.execute("COMMIT")
            return run_id
        except Exception:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.close()


def finish_job_run(
    run_id: int,
    *,
    status: str,
    message: str | None = None,
    stats: dict[str, Any] | None = None,
    db_path: Any = None,
) -> None:
    """Завершает запись job_runs: конец, статус, сообщение, статистика."""
    if status not in _VALID_RUN_STATUSES:
        status = "error"
    stats_text = json.dumps(stats, ensure_ascii=False) if stats else None
    with service_db_session(db_path) as conn:
        conn.execute(
            "UPDATE job_runs SET finished_at = datetime('now'), status = ?, message = ?, "
            "stats = ? WHERE id = ?",
            (status, message, stats_text, run_id),
        )


def fail_stale_runs(db_path: Any = None) -> int:
    """Помечает зависшие записи running как ошибки (перезапуск сервера)."""
    with service_db_session(db_path) as conn:
        cur = conn.execute(
            "UPDATE job_runs SET finished_at = datetime('now'), status = 'error', "
            "message = 'Прервано: сервер перезапущен во время выполнения' "
            "WHERE status = 'running'"
        )
        return int(cur.rowcount)


def execute_job_payload(
    job: JobRecord,
    pool_manager: Any,
    db_path: Any = None,
) -> dict[str, Any]:
    """Выполняет полезную нагрузку задания (запрос или сценарий) и возвращает статистику."""
    if job.type == "sync":
        raise AppError(
            code="sync_not_implemented",
            message="Выполнение заданий синхронизации будет добавлено на Этапе 6",
            http_status=400,
        )
    config = get_connection_config(job.connection_id, db_path=db_path)

    if job.type == "query":
        result = execute_query(
            pool_manager=pool_manager,
            connection_id=job.connection_id,
            config=config,
            sql=job.payload["sql"],
            limit=job.payload.get("limit"),
            timeout_ms=job.payload.get("timeout_ms"),
        )
        return {
            "kind": "query",
            "status": result.status,
            "row_count": result.row_count,
            "duration_ms": result.duration_ms,
            "message": result.message,
        }

    result = execute_script(
        pool_manager=pool_manager,
        connection_id=job.connection_id,
        config=config,
        sql=job.payload["script"],
        timeout_ms=job.payload.get("timeout_ms"),
    )
    rows_affected = sum(
        item.row_count for item in result.results if item.status == "ok" and item.kind == "execute"
    )
    return {
        "kind": "script",
        "status": result.status,
        "total_statements": result.total_statements,
        "executed_statements": result.executed_statements,
        "rows_affected": rows_affected,
        "duration_ms": result.duration_ms,
        "message": (
            f"Операторов выполнено: {result.executed_statements} из {result.total_statements}"
        ),
    }


def complete_once_job(job_id: int, db_path: Any = None) -> None:
    """Отключает однократное задание после запуска (повторно не сработает)."""
    with service_db_session(db_path) as conn:
        conn.execute(
            "UPDATE jobs SET enabled = 0, next_run = NULL WHERE id = ? AND schedule_type = 'once'",
            (job_id,),
        )


async def run_job_once(
    *,
    job_id: int,
    pool_manager: Any,
    db_path: Any = None,
    manual: bool = False,
) -> dict[str, Any]:
    """Один запуск задания: guard, выполнение, запись результата, отключение once.

    Возвращает сводку: run_id, status (ok | error | skipped), message, stats.
    Исключения не пробрасывает: ошибка записывается в job_runs.
    """
    try:
        job = await asyncio.to_thread(get_job, job_id, db_path)
    except AppError as exc:
        logger.warning("Задание id=%s не найдено при запуске: %s", job_id, exc.message)
        return {"job_id": job_id, "run_id": None, "status": "error", "message": exc.message}

    run_id = await asyncio.to_thread(try_start_job_run, job_id, db_path)
    if run_id is None:
        logger.info("Запуск задания id=%s пропущен: задание уже выполняется", job_id)
        return {
            "job_id": job_id,
            "run_id": None,
            "status": "skipped",
            "message": "Запуск пропущен: задание уже выполняется",
        }

    started = monotonic()
    try:
        stats = await asyncio.to_thread(execute_job_payload, job, pool_manager, db_path)
        wall_ms = int((monotonic() - started) * 1000)
        full_stats = {**stats, "wall_duration_ms": wall_ms, "manual": manual}
        run_status = "ok" if stats.get("status") == "ok" else "error"
        await asyncio.to_thread(
            finish_job_run,
            run_id,
            status=run_status,
            message=stats.get("message"),
            stats=full_stats,
            db_path=db_path,
        )
        logger.info(
            "Задание id=%s (%s) выполнено: статус=%s, %s мс",
            job_id,
            job.name,
            run_status,
            wall_ms,
        )
        result = {
            "job_id": job_id,
            "run_id": run_id,
            "status": run_status,
            "message": stats.get("message", ""),
            "stats": full_stats,
        }
    except Exception as exc:  # ошибка изолируется: планировщик продолжает работу
        wall_ms = int((monotonic() - started) * 1000)
        await asyncio.to_thread(
            finish_job_run,
            run_id,
            status="error",
            message=str(exc),
            stats={"wall_duration_ms": wall_ms, "manual": manual, "error": type(exc).__name__},
            db_path=db_path,
        )
        logger.exception("Задание id=%s (%s) завершилось ошибкой", job_id, job.name)
        result = {
            "job_id": job_id,
            "run_id": run_id,
            "status": "error",
            "message": str(exc),
            "stats": {"wall_duration_ms": wall_ms, "manual": manual},
        }

    if job.schedule_type == "once":
        await asyncio.to_thread(complete_once_job, job_id, db_path)
    return result
