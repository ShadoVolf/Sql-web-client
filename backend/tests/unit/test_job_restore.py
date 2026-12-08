"""Тесты восстановления заданий и next_run после перезапуска сервера (P5.5)."""

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.services.connections import create_connection
from app.services.job_runner import list_job_runs
from app.services.jobs import create_job, get_job, set_job_enabled
from app.services.pool import ConnectionPoolManager
from app.services.scheduler import JobSchedulerService

INTERVAL = timedelta(milliseconds=200)


def _init_dbs(tmp_path: Path) -> tuple[Path, int]:
    from app.db.init_db import apply_schema

    db_path = tmp_path / "service.db"
    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()

    target = tmp_path / "target.db"
    tc = sqlite3.connect(target)
    tc.executescript("CREATE TABLE marks (id INTEGER PRIMARY KEY, tag TEXT);")
    tc.commit()
    tc.close()

    stored = create_connection(
        "restore-sqlite", "sqlite", {"file_path": str(target)}, db_path=db_path
    )
    return db_path, stored.id


def _make_service(env: dict, lock_name: str, **kwargs) -> JobSchedulerService:
    return JobSchedulerService(
        pool_manager=env["pool"],
        db_path=env["db"],
        lock_path=env["tmp"] / lock_name,
        resync_seconds=3600,
        **kwargs,
    )


@pytest.fixture()
def env(tmp_path: Path):
    db_path, conn_id = _init_dbs(tmp_path)
    return {"db": db_path, "conn_id": conn_id, "pool": ConnectionPoolManager(), "tmp": tmp_path}


def test_restart_restores_jobs_and_next_run(env) -> None:
    """После перезапуска задания из БД снова зарегистрированы, next_run обновлен."""
    job = create_job(
        name="restore-cron",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="cron",
        schedule_value="0 3 * * *",
        db_path=env["db"],
    )

    async def scenario() -> tuple[bool, bool, str | None, str | None]:
        first = _make_service(env, "a.lock")
        first.start()
        await asyncio.sleep(INTERVAL.total_seconds())
        next_run_1 = get_job(job.id, env["db"]).next_run
        registered_1 = first._scheduler.get_job(str(job.id)) is not None  # noqa: SLF001
        await first.stop()

        # "Перезапуск сервера": новый сервис, тот же jobstore и БД
        second = _make_service(env, "a.lock")
        second.start()
        await asyncio.sleep(INTERVAL.total_seconds())
        registered_2 = second._scheduler.get_job(str(job.id)) is not None  # noqa: SLF001
        next_run_2 = get_job(job.id, env["db"]).next_run
        await second.stop()
        return registered_1, registered_2, next_run_1, next_run_2

    registered_1, registered_2, next_run_1, next_run_2 = asyncio.run(scenario())
    assert registered_1 is True
    assert registered_2 is True, "задание должно восстановиться после перезапуска"
    assert next_run_1 is not None
    assert next_run_2 is not None
    assert datetime.fromisoformat(next_run_2) == datetime.fromisoformat(next_run_1)


def test_once_job_within_grace_fires_after_restart(env) -> None:
    """Однократное задание, чье время ушло в пределах льготного окна, запускается."""
    future = datetime.now(UTC) + timedelta(seconds=1)
    job = create_job(
        name="grace-once",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "INSERT INTO marks (tag) VALUES ('grace')"},
        schedule_type="once",
        schedule_value=future.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        db_path=env["db"],
    )

    async def scenario() -> None:
        # Время запуска наступает, пока "сервер не работает"
        await asyncio.sleep(2)
        svc = _make_service(env, "b.lock", misfire_grace_time=60)
        svc.start()
        await asyncio.sleep(1)
        await svc.stop()

    asyncio.run(scenario())

    runs = list_job_runs(job_id=job.id, db_path=env["db"])
    assert runs, "задание в пределах льготного окна должно выполниться"
    assert runs[0]["status"] == "ok"
    after = get_job(job.id, env["db"])
    assert after.enabled is False  # once-задание отключено после выполнения


def test_once_job_beyond_grace_marked_missed(env) -> None:
    """Однократное задание с прошедшим временем помечается пропущенным и отключается."""
    future = datetime.now(UTC) + timedelta(seconds=1)
    job = create_job(
        name="missed-once",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "INSERT INTO marks (tag) VALUES ('missed')"},
        schedule_type="once",
        schedule_value=future.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
        db_path=env["db"],
    )

    async def scenario() -> None:
        await asyncio.sleep(3)  # время запуска давно прошло
        svc = _make_service(env, "c.lock", misfire_grace_time=1)
        svc.start()
        await asyncio.sleep(1)
        await svc.stop()

    asyncio.run(scenario())

    after = get_job(job.id, env["db"])
    assert after.enabled is False, "пропущенное once-задание должно быть отключено"
    assert after.next_run is None
    runs = list_job_runs(job_id=job.id, db_path=env["db"])
    assert len(runs) == 1
    assert runs[0]["status"] == "cancelled"
    assert "пропущено" in (runs[0]["message"] or "").lower() or "ушло" in (runs[0]["message"] or "")


def test_deleted_job_removed_from_jobstore(env) -> None:
    """Задание, удаленное из БД между запусками, убирается из jobstore."""
    job = create_job(
        name="doomed-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="cron",
        schedule_value="0 3 * * *",
        db_path=env["db"],
    )

    async def scenario() -> bool:
        first = _make_service(env, "d.lock")
        first.start()
        await asyncio.sleep(INTERVAL.total_seconds())
        await first.stop()

        # Задание удалили, пока сервер "стоял"
        with sqlite3.connect(env["db"]) as conn:
            conn.execute("DELETE FROM jobs WHERE id = ?", (job.id,))

        second = _make_service(env, "d.lock")
        second.start()
        await asyncio.sleep(INTERVAL.total_seconds())
        try:
            return second._scheduler.get_job(str(job.id)) is None  # noqa: SLF001
        finally:
            await second.stop()

    assert asyncio.run(scenario()) is True


def test_disabled_job_not_registered_after_restart(env) -> None:
    """Выключенное задание не планируется после перезапуска."""
    job = create_job(
        name="disabled-job",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "SELECT 1"},
        schedule_type="interval",
        schedule_value="1",
        db_path=env["db"],
    )
    set_job_enabled(job.id, False, db_path=env["db"])

    async def scenario() -> tuple[bool, int]:
        svc = _make_service(env, "e.lock")
        svc.start()
        await asyncio.sleep(2)
        try:
            registered = svc._scheduler.get_job(str(job.id)) is not None  # noqa: SLF001
            runs = len(list_job_runs(job_id=job.id, db_path=env["db"]))
            return registered, runs
        finally:
            await svc.stop()

    registered, runs = asyncio.run(scenario())
    assert registered is False
    assert runs == 0


def test_interval_job_resumes_after_restart(env) -> None:
    """Интервальное задание продолжает срабатывать после перезапуска сервера."""
    job = create_job(
        name="resume-interval",
        type="query",
        connection_id=env["conn_id"],
        payload={"sql": "INSERT INTO marks (tag) VALUES ('r')"},
        schedule_type="interval",
        schedule_value="1",
        db_path=env["db"],
    )

    async def scenario() -> int:
        first = _make_service(env, "f.lock")
        first.start()
        await asyncio.sleep(1.5)
        await first.stop()
        runs_before = len(list_job_runs(job_id=job.id, db_path=env["db"]))

        second = _make_service(env, "f.lock")
        second.start()
        await asyncio.sleep(2.5)
        await second.stop()
        runs_after = len(list_job_runs(job_id=job.id, db_path=env["db"]))
        return runs_after - runs_before

    fired = asyncio.run(scenario())
    assert fired >= 1, "задание должно продолжить срабатывать после перезапуска"
