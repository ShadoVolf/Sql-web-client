"""Планировщик заданий на APScheduler с персистентным jobstore (P5.3).

Особенности:
- jobstore в служебной SQLite (таблица apscheduler_jobs), задания переживают рестарт;
- выбор лидера через файловый лок: расписание ведет только один воркер gunicorn;
- периодическая ресинхронизация из таблицы jobs: изменения через API видны лидеру
  без прямого обмена между процессами;
- защита от параллельного запуска одного задания - в job_runner.try_start_job_run.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from apscheduler.events import (
    EVENT_JOB_ERROR,
    EVENT_JOB_EXECUTED,
    EVENT_JOB_MISSED,
    JobExecutionEvent,
)
from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.service_db import service_db_session
from app.services.job_runner import (
    fail_stale_runs,
    finish_job_run,
    run_job_once,
    try_start_job_run,
)
from app.services.jobs import JobRecord, list_jobs
from app.services.schedules import (
    format_next_run,
    get_scheduler_timezone,
    parse_interval_value,
    parse_once_value,
)
from app.services.sync_runs import fail_stale_sync_runs

logger = logging.getLogger(__name__)

JOBSTORE_TABLE = "apscheduler_jobs"


def build_trigger(schedule_type: str, schedule_value: str, tz: ZoneInfo) -> Any:
    """Собирает триггер APScheduler по типу расписания."""
    if schedule_type == "once":
        return DateTrigger(run_date=parse_once_value(schedule_value, tz=tz))
    if schedule_type == "cron":
        return CronTrigger.from_crontab(schedule_value, timezone=tz)
    if schedule_type == "interval":
        return IntervalTrigger(seconds=parse_interval_value(schedule_value), timezone=tz)
    raise AppError(
        code="invalid_schedule_type",
        message=f"Неизвестный тип расписания: {schedule_type!r}",
        http_status=400,
    )


class LeaderLock:
    """Файловый лок выбора лидера (POSIX). На платформах без flock всегда лидер."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._fh = None

    def try_acquire(self) -> bool:
        try:
            import fcntl  # noqa: PLC0415 - недоступен на Windows
        except ImportError:
            return True
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self._path, "a+")
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            return False
        fh.seek(0)
        fh.truncate()
        fh.write(f"{os.getpid()}\n")
        fh.flush()
        self._fh = fh
        return True

    def release(self) -> None:
        if self._fh is None:
            return
        try:
            import fcntl  # noqa: PLC0415

            fcntl.flock(self._fh.fileno(), fcntl.LOCK_UN)
        except (ImportError, OSError):
            pass
        finally:
            self._fh.close()
            self._fh = None


@dataclass(slots=True)
class SchedulerRuntime:
    """Среда выполнения для функции заданий (доступна и после загрузки из jobstore)."""

    pool_manager: Any
    db_path: Path | None
    broadcaster: Any = None


# Глобальная среда: pickled-функция jobstore ссылается на модуль, а не на инстанс.
_runtime: SchedulerRuntime | None = None


async def scheduler_job_entry(job_id: int) -> None:
    """Точка входа запуска задания APScheduler (ссылка хранится в jobstore)."""
    if _runtime is None:
        logger.warning("Задание id=%s пропущено: среда планировщика не инициализирована", job_id)
        return
    await run_job_once(
        job_id=job_id,
        pool_manager=_runtime.pool_manager,
        db_path=_runtime.db_path,
        manual=False,
    )


class JobSchedulerService:
    """Обертка APScheduler: регистрация заданий из БД, лидерство, ресинхронизация."""

    def __init__(
        self,
        *,
        pool_manager: Any,
        db_path: Path | None = None,
        broadcaster: Any = None,
        timezone: ZoneInfo | None = None,
        misfire_grace_time: int | None = None,
        resync_seconds: int | None = None,
        lock_path: Path | None = None,
    ) -> None:
        settings = get_settings()
        self.db_path = Path(db_path) if db_path is not None else Path(settings.database_path)
        self.timezone = timezone if timezone is not None else get_scheduler_timezone()
        self.misfire_grace_time = (
            misfire_grace_time
            if misfire_grace_time is not None
            else settings.scheduler_misfire_grace_seconds
        )
        self.resync_seconds = (
            resync_seconds if resync_seconds is not None else settings.scheduler_resync_seconds
        )
        self.lock_path = (
            lock_path if lock_path is not None else self.db_path.parent / "scheduler.lock"
        )
        self.pool_manager = pool_manager
        self.broadcaster = broadcaster
        self.is_leader = False
        self._scheduler: AsyncIOScheduler | None = None
        self._lock: LeaderLock | None = None
        self._resync_task: asyncio.Task[None] | None = None

    @property
    def running(self) -> bool:
        return self._scheduler is not None and self._scheduler.running

    # ---------- Жизненный цикл ----------

    def start(self) -> None:
        """Старт планировщика: только один воркер становится лидером."""
        lock = LeaderLock(self.lock_path)
        if not lock.try_acquire():
            logger.info("Планировщик: расписание уже ведет другой воркер")
            return
        self._lock = lock
        self.is_leader = True

        # Среда выполнения доступна pickled-функциям jobstore этого воркера
        global _runtime
        _runtime = SchedulerRuntime(
            pool_manager=self.pool_manager,
            db_path=self.db_path,
            broadcaster=self.broadcaster,
        )

        store = SQLAlchemyJobStore(
            url=f"sqlite:///{self.db_path.as_posix()}",
            tablename=JOBSTORE_TABLE,
        )
        self._scheduler = AsyncIOScheduler(
            jobstores={"default": store},
            timezone=self.timezone,
            job_defaults={"coalesce": True, "max_instances": 1},
        )
        self._scheduler.add_listener(
            self._on_job_event, EVENT_JOB_EXECUTED | EVENT_JOB_ERROR | EVENT_JOB_MISSED
        )
        self._scheduler.start()
        self.recover_stale_runs()
        self.sync_from_db()
        self._resync_task = asyncio.create_task(self._resync_loop())
        logger.info(
            "Планировщик запущен (лидер, зона %s, ресинхронизация каждые %s c)",
            self.timezone,
            self.resync_seconds,
        )

    async def stop(self) -> None:
        """Остановка планировщика и освобождение лока."""
        if self._resync_task is not None:
            self._resync_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._resync_task
            self._resync_task = None
        if self._scheduler is not None:
            if self._scheduler.running:
                self._scheduler.shutdown(wait=True)
            self._scheduler = None
        if self._lock is not None:
            self._lock.release()
            self._lock = None
        self.is_leader = False
        global _runtime
        if _runtime is not None and _runtime.pool_manager is self.pool_manager:
            _runtime = None
        logger.info("Планировщик остановлен")

    # ---------- Синхронизация с таблицей jobs ----------

    def recover_stale_runs(self) -> None:
        """Помечает зависшие запуски при старте планировщика.

        Вызывается только при старте: предыдущий процесс сервера (и его потоки
        прогонов) гарантированно мертв. Периодическая ресинхронизация сюда не
        заходит: она работает каждые scheduler_resync секунд, и прогон, идущий
        дольше интервала ресинхронизации (например, большую таблицу MySQL),
        был бы ложно помечен «Прервано: сервер перезапущен» прямо во время
        работы, а задача получила бы второй параллельный прогон.
        """
        stale = fail_stale_runs(self.db_path)
        if stale:
            logger.warning("Отмечено зависших запусков после сбоя: %s", stale)
        stale_sync = fail_stale_sync_runs(self.db_path)
        if stale_sync:
            logger.warning("Отмечено зависших прогонов синхронизации после сбоя: %s", stale_sync)

    def sync_from_db(self) -> None:
        """Приводит jobstore в соответствие с таблицей jobs (идемпотентно).

        Восстановление после перезапуска (P5.5): включает задания из БД,
        убирает выключенные и удаленные, обновляет next_run. Зависшие запуски
        не трогает: их отмечает recover_stale_runs один раз при старте, иначе
        периодическая ресинхронизация ложно прерывает идущие прогоны.
        """
        jobs = list_jobs(self.db_path)
        known_ids = {job.id for job in jobs}

        # Задания, удаленные из БД между запусками, больше не должны срабатывать
        if self._scheduler is not None:
            for ap_job in list(self._scheduler.get_jobs()):
                with contextlib.suppress(ValueError):
                    if int(ap_job.id) not in known_ids:
                        self.unregister_job(int(ap_job.id))

        for job in jobs:
            if job.enabled:
                self.register_job(job)
            else:
                self.unregister_job(job.id)

    def register_job(self, job: JobRecord) -> None:
        """Регистрирует (или обновляет) задание в APScheduler."""
        if self._scheduler is None:
            return
        trigger = build_trigger(job.schedule_type, job.schedule_value, self.timezone)
        ap_job = self._scheduler.add_job(
            scheduler_job_entry,
            trigger=trigger,
            id=str(job.id),
            name=job.name,
            kwargs={"job_id": job.id},
            replace_existing=True,
            misfire_grace_time=self.misfire_grace_time,
            coalesce=True,
            max_instances=1,
        )
        self._write_next_run(job.id, ap_job.next_run_time)

    def unregister_job(self, job_id: int) -> None:
        """Удаляет задание из APScheduler, если оно там есть."""
        if self._scheduler is None:
            return
        try:
            self._scheduler.remove_job(str(job_id))
        except Exception:
            pass

    def _write_next_run(self, job_id: int, moment: Any) -> None:
        text = format_next_run(moment) if moment is not None else None
        with service_db_session(self.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET next_run = ? WHERE id = ?",
                (text, job_id),
            )

    async def _resync_loop(self) -> None:
        """Периодическая ресинхронизация: изменения из других воркеров подхватываются."""
        while True:
            await asyncio.sleep(max(1, self.resync_seconds))
            try:
                self.sync_from_db()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Ошибка ресинхронизации планировщика")

    # ---------- События APScheduler ----------

    def _on_job_event(self, event: JobExecutionEvent) -> None:
        try:
            job_id = int(event.job_id)
        except (TypeError, ValueError):
            return
        if event.code == EVENT_JOB_MISSED:
            # Пропущенный запуск (например, сервер стоял): отключаем once-задание
            self._handle_missed(job_id)
        elif event.code == EVENT_JOB_EXECUTED:
            self._refresh_next_run(job_id)
        elif event.code == EVENT_JOB_ERROR:
            self._refresh_next_run(job_id)

    def _handle_missed(self, job_id: int) -> None:
        logger.warning("Задание id=%s пропущено: время запуска ушло (misfire)", job_id)
        run_id = try_start_job_run(job_id, self.db_path)
        if run_id is not None:
            finish_job_run(
                run_id,
                status="cancelled",
                message="Запуск пропущен: время срабатывания ушло (misfire)",
                stats={"missed": True},
                db_path=self.db_path,
            )
        with service_db_session(self.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET enabled = 0, next_run = NULL "
                "WHERE id = ? AND schedule_type = 'once'",
                (job_id,),
            )

    def _refresh_next_run(self, job_id: int) -> None:
        if self._scheduler is None:
            return
        try:
            ap_job = self._scheduler.get_job(str(job_id))
        except Exception:
            ap_job = None
        moment = getattr(ap_job, "next_run_time", None)
        self._write_next_run(job_id, moment)
