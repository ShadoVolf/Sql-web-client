"""Тесты планировщика APScheduler: jobstore, лидерство, защита от параллельного запуска (P5.3)."""

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.core.errors import AppError
from app.services.connections import create_connection
from app.services.job_runner import (
    complete_once_job,
    execute_job_payload,
    fail_stale_runs,
    finish_job_run,
    run_job_once,
    try_start_job_run,
)
from app.services.jobs import create_job, get_job
from app.services.pool import ConnectionPoolManager
from app.services.scheduler import (
    JobSchedulerService,
    LeaderLock,
    build_trigger,
)
from app.services.schedules import format_next_run

MSK = ZoneInfo("Europe/Moscow")


def _init_service_db(db_path: Path) -> None:
    from app.db.init_db import apply_schema

    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()


def _prepare_target_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE counter (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts TEXT DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def env(tmp_path: Path):
    """Готовит служебную БД, целевую SQLite и пул соединений."""
    _init_service_db(tmp_path / "service.db")
    _prepare_target_db(tmp_path / "target.db")
    stored = create_connection(
        "sched",
        "sqlite",
        {"file_path": str(tmp_path / "target.db")},
        db_path=tmp_path / "service.db",
    )
    pool = ConnectionPoolManager()
    return {"db": tmp_path / "service.db", "conn_id": stored.id, "pool": pool, "tmp": tmp_path}


# ---------- Триггеры ----------


def test_build_trigger_once() -> None:
    trigger = build_trigger("once", "2030-01-01T12:00:00+03:00", MSK)
    assert trigger is not None


def test_build_trigger_cron() -> None:
    trigger = build_trigger("cron", "0 3 * * *", MSK)
    assert trigger is not None


def test_build_trigger_interval() -> None:
    trigger = build_trigger("interval", "60", MSK)
    assert trigger is not None


def test_build_trigger_unknown_type() -> None:
    with pytest.raises(AppError):
        build_trigger("weekly", "x", MSK)


# ---------- Защита от параллельного запуска ----------


def test_try_start_job_run_guard(env) -> None:
    job = create_job(
        name="guard-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "INSERT INTO counter (ts) VALUES ('x')"},
        schedule_type="interval",
        schedule_value="60",
        db_path=env["db"],
    )
    run1 = try_start_job_run(job.id, env["db"])
    assert run1 is not None
    # Повторный запуск того же задания, пока идет первый, отклоняется
    run2 = try_start_job_run(job.id, env["db"])
    assert run2 is None
    finish_job_run(run1, status="ok", message="готово", stats={"rows": 1}, db_path=env["db"])
    # После завершения запуск снова возможен
    run3 = try_start_job_run(job.id, env["db"])
    assert run3 is not None
    finish_job_run(run3, status="ok", db_path=env["db"])


def test_fail_stale_runs(env) -> None:
    job = create_job(
        name="stale-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="interval",
        schedule_value="60",
        db_path=env["db"],
    )
    run_id = try_start_job_run(job.id, env["db"])
    assert run_id is not None
    count = fail_stale_runs(env["db"])
    assert count == 1
    with sqlite3.connect(env["db"]) as conn:
        row = conn.execute(
            "SELECT status, message FROM job_runs WHERE id = ?", (run_id,)
        ).fetchone()
    assert row[0] == "error"
    assert "Перезапущен" in row[1] or "перезапущен" in row[1]


def test_resync_does_not_fail_live_runs(env) -> None:
    """Периодическая ресинхронизация не помечает идущие прогоны зависшими.

    Раньше sync_from_db каждые 15 секунд помечал ВСЕ записи running как
    «Прервано: сервер перезапущен», даже пока прогон шел: длительная
    синхронизация MySQL «падала» на ровном месте и могла запуститься второй
    параллельный прогон. Отмечать зависшие можно только при старте сервера.
    """
    from app.services.sync_tasks import create_sync_task

    job = create_job(
        name="long-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="interval",
        schedule_value="60",
        db_path=env["db"],
    )
    task = create_sync_task(
        name="live-sync",
        source={"connection_id": env["conn_id"], "database": None, "table": "counter"},
        target={"connection_id": env["conn_id"], "database": None, "table": "counter_copy"},
        mode="replace",
        db_path=env["db"],
    )

    async def scenario() -> tuple[int, int]:
        svc = JobSchedulerService(
            pool_manager=env["pool"],
            db_path=env["db"],
            lock_path=env["tmp"] / "live.lock",
            resync_seconds=1,
        )
        svc.start()
        try:
            from app.services.sync_runs import try_start_sync_run

            # запуски «идут» уже после старта: ресинхронизация видит их running
            job_run_id = try_start_job_run(job.id, env["db"])
            sync_run_id = try_start_sync_run(task.id, mode="replace", db_path=env["db"])
            await asyncio.sleep(2.5)  # минимум две ресинхронизации
            return job_run_id, sync_run_id
        finally:
            await svc.stop()

    job_run_id, sync_run_id = asyncio.run(scenario())

    with sqlite3.connect(env["db"]) as conn:
        job_status = conn.execute(
            "SELECT status FROM job_runs WHERE id = ?", (job_run_id,)
        ).fetchone()[0]
        sync_status = conn.execute(
            "SELECT status FROM sync_runs WHERE id = ?", (sync_run_id,)
        ).fetchone()[0]
    assert job_status == "running", "ресинхронизация не должна помечать идущий запуск"
    assert sync_status == "running", "ресинхронизация не должна помечать идущий прогон"


def test_startup_recovers_stale_runs(env) -> None:
    """Старт планировщика (после перезапуска сервера) помечает зависшие прогоны."""
    from app.services.sync_runs import try_start_sync_run
    from app.services.sync_tasks import create_sync_task

    job = create_job(
        name="crashed-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="interval",
        schedule_value="60",
        db_path=env["db"],
    )
    job_run_id = try_start_job_run(job.id, env["db"])
    task = create_sync_task(
        name="crashed-sync",
        source={"connection_id": env["conn_id"], "database": None, "table": "counter"},
        target={"connection_id": env["conn_id"], "database": None, "table": "counter_copy"},
        mode="replace",
        db_path=env["db"],
    )
    sync_run_id = try_start_sync_run(task.id, mode="replace", db_path=env["db"])

    async def scenario() -> None:
        svc = JobSchedulerService(
            pool_manager=env["pool"],
            db_path=env["db"],
            lock_path=env["tmp"] / "crashed.lock",
        )
        svc.start()
        await svc.stop()

    asyncio.run(scenario())

    with sqlite3.connect(env["db"]) as conn:
        job_row = conn.execute(
            "SELECT status, message FROM job_runs WHERE id = ?", (job_run_id,)
        ).fetchone()
        sync_row = conn.execute(
            "SELECT status, message FROM sync_runs WHERE id = ?", (sync_run_id,)
        ).fetchone()
    assert job_row[0] == "error"
    assert "перезапущен" in job_row[1].lower()
    assert sync_row[0] == "error"
    assert "перезапущен" in sync_row[1].lower()


# ---------- Выполнение payload ----------


def test_execute_job_payload_query(env) -> None:
    job = create_job(
        name="payload-query",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "INSERT INTO counter (ts) VALUES ('a')"},
        schedule_type="interval",
        schedule_value="60",
        db_path=env["db"],
    )
    stats = execute_job_payload(job, env["pool"], db_path=env["db"])
    assert stats["kind"] == "query"
    assert stats["status"] == "ok"
    assert stats["row_count"] == 1


def test_execute_job_payload_script(env) -> None:
    job = create_job(
        name="payload-script",
        type="script",
        connection_id=env["conn_id"],
        payload={
            "script": "INSERT INTO counter (ts) VALUES ('b');\nINSERT INTO counter (ts) VALUES ('c');"
        },
        schedule_type="interval",
        schedule_value="60",
        db_path=env["db"],
    )
    stats = execute_job_payload(job, env["pool"], db_path=env["db"])
    assert stats["kind"] == "script"
    assert stats["total_statements"] == 2
    assert stats["executed_statements"] == 2
    assert stats["rows_affected"] == 2


def test_execute_job_payload_sync_missing_task(env) -> None:
    """Задание типа sync с несуществующей задачей - понятная ошибка (Этап 6)."""
    job = create_job(
        name="payload-sync",
        type="sync",
        connection_id=None,
        payload={"sync_task_id": 99999},
        schedule_type="interval",
        schedule_value="60",
        db_path=env["db"],
    )
    with pytest.raises(AppError) as err:
        execute_job_payload(job, env["pool"], db_path=env["db"])
    assert err.value.code == "sync_task_not_found"


def test_run_job_once_error_is_recorded(env) -> None:
    job = create_job(
        name="failing-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "INSERT INTO missing_table VALUES (1)"},
        schedule_type="interval",
        schedule_value="60",
        db_path=env["db"],
    )

    async def scenario() -> dict:
        return await run_job_once(job_id=job.id, pool_manager=env["pool"], db_path=env["db"])

    result = asyncio.run(scenario())
    assert result["status"] == "error"
    assert result["run_id"] is not None
    with sqlite3.connect(env["db"]) as conn:
        row = conn.execute(
            "SELECT status, message FROM job_runs WHERE id = ?", (result["run_id"],)
        ).fetchone()
    assert row[0] == "error"
    assert row[1]


def test_run_job_once_skips_when_running(env) -> None:
    job = create_job(
        name="busy-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="interval",
        schedule_value="60",
        db_path=env["db"],
    )
    active = try_start_job_run(job.id, env["db"])
    assert active is not None

    async def scenario() -> dict:
        return await run_job_once(job_id=job.id, pool_manager=env["pool"], db_path=env["db"])

    result = asyncio.run(scenario())
    assert result["status"] == "skipped"
    finish_job_run(active, status="ok", db_path=env["db"])


def test_complete_once_job_disables(env) -> None:
    future = (datetime.now(UTC) + timedelta(days=1)).strftime("%Y-%m-%dT%H:%M")
    job = create_job(
        name="once-complete",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="once",
        schedule_value=future,
        db_path=env["db"],
    )
    assert job.enabled is True
    complete_once_job(job.id, env["db"])
    after = get_job(job.id, env["db"])
    assert after.enabled is False
    assert after.next_run is None


# ---------- Лок лидера ----------


def test_leader_lock_single_winner(tmp_path: Path) -> None:
    lock_path = tmp_path / "leader.lock"
    first = LeaderLock(lock_path)
    second = LeaderLock(lock_path)
    assert first.try_acquire() is True
    assert second.try_acquire() is False
    first.release()
    assert second.try_acquire() is True
    second.release()


def test_two_services_only_one_leader(env) -> None:
    async def scenario() -> tuple[bool, bool]:
        svc_a = JobSchedulerService(
            pool_manager=env["pool"], db_path=env["db"], lock_path=env["tmp"] / "l.lock"
        )
        svc_b = JobSchedulerService(
            pool_manager=env["pool"], db_path=env["db"], lock_path=env["tmp"] / "l.lock"
        )
        svc_a.start()
        svc_b.start()
        leaders = (svc_a.is_leader, svc_b.is_leader)
        await svc_a.stop()
        await svc_b.stop()
        return leaders

    assert asyncio.run(scenario()) == (True, False)


# ---------- Jobstore и срабатывание ----------


def test_scheduler_fires_interval_job(env) -> None:
    create_job(
        name="fast-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "INSERT INTO counter (ts) VALUES ('fired')"},
        schedule_type="interval",
        schedule_value="1",
        db_path=env["db"],
    )

    async def scenario() -> None:
        svc = JobSchedulerService(
            pool_manager=env["pool"],
            db_path=env["db"],
            lock_path=env["tmp"] / "s.lock",
            resync_seconds=3600,
        )
        svc.start()
        try:
            await asyncio.sleep(2.5)
        finally:
            await svc.stop()

    asyncio.run(scenario())

    with sqlite3.connect(env["db"]) as conn:
        rows = conn.execute(
            "SELECT status FROM job_runs WHERE job_id = (SELECT id FROM jobs WHERE name = 'fast-job')"
        ).fetchall()
    assert rows, "задание должно было сработать хотя бы раз"
    assert all(row[0] == "ok" for row in rows)
    with sqlite3.connect(env["tmp"] / "target.db") as conn:
        fired = conn.execute("SELECT COUNT(*) FROM counter").fetchone()[0]
    assert fired >= 1


def test_jobstore_persists_across_restart(env) -> None:
    job = create_job(
        name="persistent-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="cron",
        schedule_value="0 3 * * *",
        db_path=env["db"],
    )

    async def scenario() -> bool:
        svc = JobSchedulerService(
            pool_manager=env["pool"],
            db_path=env["db"],
            lock_path=env["tmp"] / "p.lock",
            resync_seconds=3600,
        )
        svc.start()
        await svc.stop()
        # Новый сервис (перезапуск сервера) читает тот же jobstore
        svc2 = JobSchedulerService(
            pool_manager=env["pool"],
            db_path=env["db"],
            lock_path=env["tmp"] / "p.lock",
            resync_seconds=3600,
        )
        svc2.start()
        try:
            return svc2._scheduler.get_job(str(job.id)) is not None  # noqa: SLF001
        finally:
            await svc2.stop()

    assert asyncio.run(scenario()) is True


def test_sync_from_db_registers_and_removes(env) -> None:
    job = create_job(
        name="synced-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="interval",
        schedule_value="600",
        db_path=env["db"],
    )

    async def scenario() -> tuple[bool, bool]:
        svc = JobSchedulerService(
            pool_manager=env["pool"],
            db_path=env["db"],
            lock_path=env["tmp"] / "r.lock",
            resync_seconds=3600,
        )
        svc.start()
        try:
            registered = svc._scheduler.get_job(str(job.id)) is not None  # noqa: SLF001
            from app.services.jobs import set_job_enabled

            set_job_enabled(job.id, False, db_path=env["db"])
            svc.sync_from_db()
            removed = svc._scheduler.get_job(str(job.id)) is None  # noqa: SLF001
            return registered, removed
        finally:
            await svc.stop()

    assert asyncio.run(scenario()) == (True, True)


def test_register_job_updates_next_run(env) -> None:
    job = create_job(
        name="next-run-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="interval",
        schedule_value="600",
        db_path=env["db"],
    )

    async def scenario() -> str | None:
        svc = JobSchedulerService(
            pool_manager=env["pool"],
            db_path=env["db"],
            lock_path=env["tmp"] / "n.lock",
            resync_seconds=3600,
        )
        svc.start()
        try:
            return get_job(job.id, env["db"]).next_run
        finally:
            await svc.stop()

    next_run = asyncio.run(scenario())
    assert next_run is not None
    parsed = datetime.fromisoformat(next_run)
    delta = parsed - datetime.now(UTC)
    assert timedelta(seconds=300) < delta <= timedelta(seconds=700)
    assert format_next_run(parsed) == next_run
