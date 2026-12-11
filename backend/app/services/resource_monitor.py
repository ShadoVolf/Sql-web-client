"""Монитор ресурсов сервера: CPU, память, диск, процесс (Этап 12).

Реализация повторяет подход RoketBot (bot_manager.collect_system_sample /
system_snapshot): psutil опционален - без него используются
os.getloadavg() и /proc/meminfo (Linux), а на Windows значения частично
недоступны и возвращаются нулями; приложение при этом работает.

Фоновый поток собирает выборки раз в resource_monitor_interval_seconds
(по умолчанию 5 с) и хранит кольцевую историю resource_monitor_history_points
точек (по умолчанию 300 = 25 минут). Снимок целиком отдается REST-эндпоинтом
GET /api/system/resources; веб-интерфейс «Монитор ресурсов» опрашивает его
и рисует графики CPU и памяти.

Сборка проходит по каждому воркеру независимо: история локальна процессу,
это нормальная семантика для мониторинга текущего воркера.
"""

from __future__ import annotations

import logging
import os
import platform
import socket
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:  # psutil - опционально: приложение работает и без него
    import psutil
except Exception:  # noqa: BLE001 - любая причина отсутствия/сбоя импорта
    psutil = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _fallback_memory() -> dict[str, float]:
    """Оценка памяти без psutil (Linux /proc/meminfo; иначе нули)."""
    try:
        info: dict[str, float] = {}
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                key, _, value = line.partition(":")
                parts = value.strip().split()
                if parts:
                    info[key.strip()] = float(parts[0])  # кБ
        total_kb = info.get("MemTotal", 0)
        avail_kb = info.get("MemAvailable", info.get("MemFree", 0))
        if total_kb:
            used_kb = max(0.0, total_kb - avail_kb)
            return {
                "memory_percent": round(used_kb / total_kb * 100.0, 1),
                "memory_used_mb": round(used_kb / 1024),
                "memory_total_mb": round(total_kb / 1024),
            }
    except Exception:  # noqa: BLE001
        pass
    return {"memory_percent": 0.0, "memory_used_mb": 0.0, "memory_total_mb": 0.0}


def collect_sample() -> dict[str, Any]:
    """Одна выборка метрик системы и процесса (как в RoketBot)."""
    sample: dict[str, Any] = {"ts": _now_iso()}
    if psutil is not None:
        try:
            proc = psutil.Process()
            mem = psutil.virtual_memory()
            disk = psutil.disk_usage(Path.cwd().anchor or "/")
            io_counters = getattr(proc, "io_counters", None)
            sample.update(
                {
                    "cpu_percent": round(psutil.cpu_percent(interval=None), 1),
                    "memory_percent": round(mem.percent, 1),
                    "memory_used_mb": round(mem.used / (1024 * 1024)),
                    "memory_total_mb": round(mem.total / (1024 * 1024)),
                    "process_cpu_percent": round(proc.cpu_percent(interval=None), 1),
                    "process_rss_mb": round(proc.memory_info().rss / (1024 * 1024)),
                    "process_threads": proc.num_threads(),
                    "disk_percent": round(disk.percent, 1),
                    "disk_free_gb": round(disk.free / (1024**3), 1),
                    "disk_total_gb": round(disk.total / (1024**3), 1),
                    "process_io_read_mb": round(io_counters().read_bytes / (1024**2), 1)
                    if io_counters
                    else None,
                    "process_io_write_mb": round(io_counters().write_bytes / (1024**2), 1)
                    if io_counters
                    else None,
                }
            )
        except Exception:  # noqa: BLE001 - частичная метрика лучше падения
            logger.debug("psutil вернул ошибку при сборе выборки", exc_info=True)
    else:
        try:
            load1 = os.getloadavg()[0]
            cores = max(1, os.cpu_count() or 1)
            sample["cpu_percent"] = round(min(100.0, load1 / cores * 100.0), 1)
            sample["load_avg_1m"] = round(load1, 2)
        except (AttributeError, OSError):
            sample["cpu_percent"] = 0.0
        sample.update(_fallback_memory())
        sample["disk_percent"] = 0.0
        sample["disk_free_gb"] = 0.0
        sample["disk_total_gb"] = 0.0
    return sample


def host_info(boot_time: float) -> dict[str, Any]:
    """Статичная информация о хосте для снимка (как в RoketBot)."""
    uname = platform.uname()
    return {
        "hostname": socket.gethostname(),
        "platform": f"{uname.system} {uname.release}",
        "arch": uname.machine,
        "cpu_cores": os.cpu_count() or 0,
        "load_avg_1m": round(os.getloadavg()[0], 2) if hasattr(os, "getloadavg") else 0.0,
        "python_version": platform.python_version(),
        "server_uptime_sec": int(time.time() - boot_time),
        "psutil": psutil is not None,
    }


class ResourceMonitor:
    """Фоновый сбор метрик с кольцевой историей (потокобезопасно)."""

    def __init__(
        self,
        *,
        interval_seconds: int = 5,
        history_points: int = 300,
        enabled: bool = True,
    ) -> None:
        self.interval_seconds = max(1, int(interval_seconds))
        self.history_points = max(10, int(history_points))
        self.enabled = bool(enabled)
        self._history: deque[dict[str, Any]] = deque(maxlen=self.history_points)
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._boot_time = time.time()

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        if not self.enabled:
            return
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        # первая выборка сразу, чтобы графики не были пустыми
        self._history.append(collect_sample())
        self._thread = threading.Thread(
            target=self._loop, name="resource-monitor", daemon=True
        )
        self._thread.start()
        logger.info(
            "Монитор ресурсов запущен: интервал %s с, история %s точек, psutil=%s",
            self.interval_seconds,
            self.history_points,
            psutil is not None,
        )

    async def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)

    def _loop(self) -> None:
        while not self._stop_event.wait(self.interval_seconds):
            try:
                sample = collect_sample()
            except Exception:  # noqa: BLE001
                logger.exception("Ошибка сбора метрик ресурсов")
                continue
            with self._lock:
                self._history.append(sample)

    # ------------------------------------------------------------ snapshot

    def snapshot(self) -> dict[str, Any]:
        """Текущая точка, история и информация о хосте."""
        with self._lock:
            history = list(self._history)
        current = history[-1] if history else collect_sample()
        return {
            "current": current,
            "history": history,
            "host": host_info(self._boot_time),
        }


# Единственный монитор процесса; создается в lifespan (main.py)
RESOURCE_MONITOR = ResourceMonitor()
