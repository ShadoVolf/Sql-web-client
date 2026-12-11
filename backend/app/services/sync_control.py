"""Управление активными прогонами синхронизации: остановка в процессе (Этап 12).

Реестр хранит по каждому запущенному прогону threading.Event: движок
проверяет его между пакетами чтения/записи и, получив сигнал, корректно
останавливает прогон - записывает статистику и журнал, помечает прогон
статусом ``stopped``. Остановка не отменяет уже зафиксированные транзакции
приемника: данные, перенесенные до остановки, остаются.

Реестр потокобезопасен: прогоны выполняются в потоках (asyncio.to_thread),
остановка приходит из асинхронного обработчика REST.

Дополнительно реестр хранит метаданные прогона (задача, пользователь,
время старта, dry-run) для списка «выполняется сейчас» на вкладке
«Лог синхронизации» и для кнопки «Остановить».
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.core.errors import AppError


class SyncCancelledError(AppError):
    """Прогон остановлен пользователем по сигналу остановки."""

    def __init__(self, message: str = "Синхронизация остановлена пользователем") -> None:
        super().__init__(
            code="sync_cancelled",
            message=message,
            http_status=409,
        )


class SyncStopOnError(AppError):
    """Прогон прерван опцией «остановка при ошибке»."""

    def __init__(self, message: str) -> None:
        super().__init__(
            code="sync_stop_on_error",
            message=message,
            http_status=400,
        )


@dataclass
class _RunHandle:
    """Метаданные активного прогона + событие остановки."""

    run_id: int
    sync_task_id: int
    task_name: str
    dry_run: bool
    user: str
    started_at: datetime = field(default_factory=datetime.now)
    stop_event: threading.Event = field(default_factory=threading.Event)

    def summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "sync_task_id": self.sync_task_id,
            "task_name": self.task_name,
            "dry_run": self.dry_run,
            "user": self.user,
            "started_at": self.started_at.isoformat(timespec="seconds"),
            "stop_requested": self.stop_event.is_set(),
        }


class SyncRunRegistry:
    """Реестр активных прогонов: run_id -> событие остановки и метаданные."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._runs: dict[int, _RunHandle] = {}

    # ---------- регистрация ----------

    def register(
        self,
        *,
        run_id: int,
        sync_task_id: int,
        task_name: str,
        dry_run: bool,
        user: str,
    ) -> threading.Event:
        """Регистрирует прогон и возвращает его событие остановки.

        Повторная регистрация того же run_id (например, остановка между
        регистрацией REST-эндпоинтом и стартом потока прогона) возвращает
        уже существующее событие: поданный сигнал не теряется.
        """
        with self._lock:
            existing = self._runs.get(int(run_id))
            if existing is not None:
                return existing.stop_event
        handle = _RunHandle(
            run_id=int(run_id),
            sync_task_id=int(sync_task_id),
            task_name=task_name,
            dry_run=bool(dry_run),
            user=user,
        )
        with self._lock:
            self._runs[handle.run_id] = handle
        return handle.stop_event

    def unregister(self, run_id: int) -> None:
        """Снимает прогон с учета (успешное завершение или сбой)."""
        with self._lock:
            self._runs.pop(int(run_id), None)

    # ---------- остановка ----------

    def request_stop(self, run_id: int) -> dict[str, Any] | None:
        """Ставит флаг остановки прогону; None - прогон не найден."""
        with self._lock:
            handle = self._runs.get(int(run_id))
            if handle is None:
                return None
            handle.stop_event.set()
            return handle.summary()

    def is_stop_requested(self, run_id: int) -> bool:
        """Проверяет флаг остановки прогона (движок вызывает между пакетами)."""
        with self._lock:
            handle = self._runs.get(int(run_id))
            return handle.stop_event.is_set() if handle is not None else False

    # ---------- чтение ----------

    def list_running(self) -> list[dict[str, Any]]:
        """Сводки активных прогонов (новые первыми)."""
        with self._lock:
            handles = sorted(self._runs.values(), key=lambda item: -item.run_id)
            return [handle.summary() for handle in handles]

    def get(self, run_id: int) -> dict[str, Any]:
        """Сводка одного активного прогона; 404, если он уже завершен."""
        with self._lock:
            handle = self._runs.get(int(run_id))
            if handle is None:
                raise AppError(
                    code="sync_run_not_running",
                    message=(
                        f"Прогон id={run_id} не выполняется (завершен, остановлен "
                        "или запущен другим воркером)"
                    ),
                    http_status=404,
                )
            return handle.summary()


# Единственный реестр процесса (воркера gunicorn). Остановка работает в
# пределах воркера: справочник задач и прогонов в служебной БД общий, но
# выполняющийся поток локален процессу. В типовой сборке 1-2 воркера и
# запуски идут с того же воркера, который обслуживает REST.
SYNC_RUN_REGISTRY = SyncRunRegistry()
