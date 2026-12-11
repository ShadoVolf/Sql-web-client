"""Живой (потоковый) журнал процессов синхронизации в памяти сервера.

Каждый прогон задачи синхронизации пишет строки лога в кольцевой буфер
(задача -> прогоны -> строки). Строки дополнительно публикуются в ws_events
как события ``sync_log``, поэтому вкладка «Лог синхронизации» в веб-приложении
видит процесс в реальном времени через WebSocket, а история добирается
REST-запросом с параметром after_seq (устойчиво к обрыву соединения).

Особенности:
- отдельный буфер на каждый прогон, а вкладки формируются по задачам:
  лог каждой задачи синхронизации - отдельная под-вкладка;
- уровни строк: info / warning / error / debug;
- кольцевые буферы ограничены (максимум строк на прогон и прогонов на
  хранилище), чтобы память не росла бесконечно;
- потокобезопасно: прогоны выполняются в потоках (asyncio.to_thread).
"""

from __future__ import annotations

import threading
from collections import OrderedDict, deque
from collections.abc import Iterator
from datetime import datetime
from typing import Any

# Лимиты хранения (защита памяти при длинных прогонах)
MAX_ENTRIES_PER_RUN = 4000
MAX_RUNS_KEPT = 100
DEFAULT_ENTRY_LIMIT = 1000

LEVELS = ("info", "warning", "error", "debug")


class _RunLog:
    """Кольцевой буфер строк лога одного прогона."""

    def __init__(
        self,
        run_id: int,
        task_id: int,
        task_name: str,
        dry_run: bool,
        max_entries: int = MAX_ENTRIES_PER_RUN,
    ) -> None:
        self.run_id = int(run_id)
        self.task_id = int(task_id)
        self.task_name = task_name
        self.dry_run = bool(dry_run)
        self.status = "running"
        self.stats: dict[str, Any] = {}
        self.created_at = datetime.now()
        self.updated_at = self.created_at
        self.entries: deque[dict[str, Any]] = deque(maxlen=max(1, int(max_entries)))
        self.seq = 0

    def summary(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "sync_task_id": self.task_id,
            "task_name": self.task_name,
            "dry_run": self.dry_run,
            "status": self.status,
            "entry_count": len(self.entries),
            "last_seq": self.seq,
            "stats": dict(self.stats),
            "created_at": self.created_at.isoformat(timespec="seconds"),
            "updated_at": self.updated_at.isoformat(timespec="seconds"),
        }


class SyncLiveLogStore:
    """Потокобезопасное хранилище живых логов: run_id -> строки лога."""

    def __init__(
        self,
        *,
        max_entries_per_run: int = MAX_ENTRIES_PER_RUN,
        max_runs_kept: int = MAX_RUNS_KEPT,
    ) -> None:
        self._lock = threading.Lock()
        self._runs: OrderedDict[int, _RunLog] = OrderedDict()
        self._max_entries = max(100, int(max_entries_per_run))
        self._max_runs = max(10, int(max_runs_kept))

    # ---------- запись ----------

    def append(
        self,
        *,
        run_id: int,
        task_id: int,
        task_name: str,
        dry_run: bool,
        level: str = "info",
        message: str,
        phase: str | None = None,
        status: str | None = None,
        stats: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Добавляет строку лога прогона и возвращает её для публикации."""
        clean_level = level if level in LEVELS else "info"
        with self._lock:
            run = self._runs.get(run_id)
            if run is None:
                run = _RunLog(
                    run_id,
                    task_id,
                    task_name,
                    dry_run,
                    max_entries=self._max_entries,
                )
                self._runs[run_id] = self._evict_locked(run)
            if status:
                run.status = status
            if stats is not None:
                run.stats = dict(stats)
            run.seq += 1
            entry = {
                "seq": run.seq,
                "ts": datetime.now().isoformat(timespec="milliseconds"),
                "level": clean_level,
                "message": str(message),
                "phase": phase,
            }
            run.entries.append(entry)
            run.updated_at = datetime.now()
            return entry

    def _evict_locked(self, new_run: _RunLog) -> _RunLog:
        """Убирает самые старые завершенные прогоны сверх лимита."""
        self._runs[new_run.run_id] = new_run
        while len(self._runs) > self._max_runs:
            for run_id, run in self._runs.items():
                if run.status != "running":
                    del self._runs[run_id]
                    break
            else:
                # все активные: убираем самый старый
                self._runs.popitem(last=False)
                break
        return self._runs[new_run.run_id]

    # ---------- чтение ----------

    def _run(self, run_id: int) -> _RunLog:
        run = self._runs.get(run_id)
        if run is None:
            raise KeyError(run_id)
        return run

    def get_entries(
        self,
        run_id: int,
        *,
        after_seq: int = 0,
        limit: int = DEFAULT_ENTRY_LIMIT,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Возвращает (сводка прогона, строки с seq больше after_seq)."""
        with self._lock:
            run = self._run(run_id)
            safe_limit = max(1, min(int(limit), DEFAULT_ENTRY_LIMIT))
            entries = [dict(entry) for entry in run.entries if entry["seq"] > after_seq][
                :safe_limit
            ]
            return run.summary(), entries

    def list_runs(self, task_id: int | None = None) -> list[dict[str, Any]]:
        """Сводки прогонов: активные сверху, затем по свежести; фильтр по задаче."""
        with self._lock:
            items = [run.summary() for run in self._runs.values()]
        if task_id is not None:
            items = [item for item in items if item["sync_task_id"] == int(task_id)]
        items.sort(key=lambda item: (item["status"] == "running", item["updated_at"]), reverse=True)
        return items

    def task_ids(self) -> list[int]:
        """Идентификаторы задач, у которых есть живые логи (для под-вкладок)."""
        with self._lock:
            return sorted({run.task_id for run in self._runs.values()})

    def last_run_for_task(self, task_id: int) -> _RunLog | None:  # noqa: F821 - внутренний тип
        with self._lock:
            found = [run for run in self._runs.values() if run.task_id == int(task_id)]
        if not found:
            return None
        found.sort(key=lambda run: (run.status == "running", run.updated_at), reverse=True)
        return found[0]

    def __iter__(self) -> Iterator[_RunLog]:  # для тестов
        with self._lock:
            return iter(list(self._runs.values()))

    # ---------- очистка ----------

    def clear_run(self, run_id: int) -> bool:
        with self._lock:
            return self._runs.pop(run_id, None) is not None

    def clear_task(self, task_id: int) -> int:
        with self._lock:
            doomed = [run_id for run_id, run in self._runs.items() if run.task_id == int(task_id)]
            for run_id in doomed:
                del self._runs[run_id]
            return len(doomed)


# Глобальное хранилище: общее для всех прогонов процесса (gunicorn-воркера)
LIVE_LOG_STORE = SyncLiveLogStore()
