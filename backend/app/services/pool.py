"""Пул соединений к БД: лимиты, pre_ping, авто-переподключение, контроль зависших запросов (P1.6)."""

from __future__ import annotations

import logging
import threading
from collections import deque
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from time import monotonic

from app.db.adapters.base import (
    AdapterError,
    ConnectionAdapter,
    ConnectionConfig,
    ConnectionFailedError,
    create_adapter,
)

logger = logging.getLogger(__name__)


class PoolExhaustedError(AdapterError):
    """Исчерпан лимит соединений в пуле в течение таймаута ожидания."""

    def __init__(self, message: str = "Превышен лимит одновременных подключений к БД") -> None:
        super().__init__(message=message, code="pool_exhausted", http_status=503)


@dataclass(slots=True)
class PoolSettings:
    """Настройки пула для одного источника данных."""

    max_size: int = 5
    acquire_timeout: float = 5.0
    idle_timeout: float = 300.0
    query_timeout: float = 30.0


@dataclass(slots=True)
class _PooledSlot:
    adapter: ConnectionAdapter
    last_used: float


@dataclass(slots=True)
class ActiveQuery:
    """Учет активного запроса для отмены и контроля зависаний."""

    query_id: str
    connection_id: int
    adapter: ConnectionAdapter
    started_at: float
    timeout_s: float
    sql_preview: str = ""


class ConnectionPool:
    """Потокобезопасный пул соединений для одного подключения."""

    def __init__(
        self,
        connection_id: int,
        config: ConnectionConfig,
        settings: PoolSettings | None = None,
    ) -> None:
        self.connection_id = connection_id
        self.config = config
        self.settings = settings or PoolSettings()
        self._cond = threading.Condition()
        self._idle: deque[_PooledSlot] = deque()
        self._active_count = 0
        self._closed = False

    def _evict_expired_locked(self, now: float) -> None:
        kept: deque[_PooledSlot] = deque()
        while self._idle:
            slot = self._idle.popleft()
            if (now - slot.last_used) > self.settings.idle_timeout:
                self._safe_close(slot.adapter)
            else:
                kept.append(slot)
        self._idle = kept

    @staticmethod
    def _safe_close(adapter: ConnectionAdapter) -> None:
        try:
            adapter.close()
        except Exception:
            pass

    def _create_and_connect(self) -> ConnectionAdapter:
        adapter = create_adapter(self.config)
        adapter.connect()
        return adapter

    def acquire(self, timeout: float | None = None) -> ConnectionAdapter:
        wait_timeout = self.settings.acquire_timeout if timeout is None else timeout
        deadline = monotonic() + max(0.0, wait_timeout)

        while True:
            reused: ConnectionAdapter | None = None
            need_create = False

            with self._cond:
                if self._closed:
                    raise ConnectionFailedError("Пул соединений закрыт")

                now = monotonic()
                self._evict_expired_locked(now)

                if self._idle:
                    slot = self._idle.pop()
                    reused = slot.adapter
                    self._active_count += 1
                elif self._active_count < self.settings.max_size:
                    self._active_count += 1
                    need_create = True
                else:
                    remaining = deadline - now
                    if remaining <= 0:
                        raise PoolExhaustedError()
                    self._cond.wait(timeout=remaining)
                    continue

            if reused is not None:
                # pre_ping + автоматическое переподключение при обрыве
                if reused.is_connected and reused.ping():
                    return reused
                logger.info(
                    "Соединение connection_id=%s потеряно, выполняем переподключение",
                    self.connection_id,
                )
                self._safe_close(reused)
                try:
                    return self._create_and_connect()
                except Exception:
                    self._decrement_active()
                    raise

            if need_create:
                try:
                    return self._create_and_connect()
                except Exception:
                    self._decrement_active()
                    raise

    def _decrement_active(self) -> None:
        with self._cond:
            self._active_count = max(0, self._active_count - 1)
            self._cond.notify()

    def release(self, adapter: ConnectionAdapter, *, broken: bool = False) -> None:
        if not broken and adapter.is_connected and getattr(adapter, "_in_transaction", False):
            # страховка: адаптер вернулся с открытой транзакцией (сбой посреди
            # пакета). Не откатим - соединение вернется в пул с блокировками
            # и устаревшим снапшотом (REPEATABLE READ), и следующий клиент
            # получит отравленное соединение
            try:
                adapter.rollback()
            except Exception:
                logger.info(
                    "Не удалось откатить транзакцию соединения connection_id=%s - закрываем его",
                    self.connection_id,
                )
                broken = True
        should_close = broken
        with self._cond:
            self._active_count = max(0, self._active_count - 1)
            if self._closed or broken or not adapter.is_connected:
                should_close = True
            else:
                self._idle.append(_PooledSlot(adapter=adapter, last_used=monotonic()))
            self._cond.notify()

        if should_close:
            self._safe_close(adapter)

    @contextmanager
    def checkout(self, timeout: float | None = None) -> Iterator[ConnectionAdapter]:
        adapter = self.acquire(timeout=timeout)
        broken = False
        try:
            yield adapter
        except ConnectionFailedError:
            broken = True
            raise
        finally:
            self.release(adapter, broken=broken)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            adapters = [slot.adapter for slot in self._idle]
            self._idle.clear()
            self._cond.notify_all()
        for adapter in adapters:
            self._safe_close(adapter)

    def stats(self) -> dict[str, int]:
        with self._cond:
            return {
                "active": self._active_count,
                "idle": len(self._idle),
                "max_size": self.settings.max_size,
            }


class ConnectionPoolManager:
    """Менеджер пулов соединений и реестр активных запросов."""

    def __init__(self, default_settings: PoolSettings | None = None) -> None:
        self._lock = threading.Lock()
        self._pools: dict[int, ConnectionPool] = {}
        self._active_queries: dict[str, ActiveQuery] = {}
        self._cancelled_queries: set[str] = set()
        self._timed_out_queries: set[str] = set()
        self._default_settings = default_settings or PoolSettings()

    def get_pool(self, connection_id: int, config: ConnectionConfig) -> ConnectionPool:
        with self._lock:
            pool = self._pools.get(connection_id)
            if pool is not None and pool.config == config:
                return pool
            if pool is not None:
                pool.close()
            pool = ConnectionPool(
                connection_id=connection_id,
                config=config,
                settings=self._default_settings,
            )
            self._pools[connection_id] = pool
            return pool

    @contextmanager
    def checkout(
        self,
        connection_id: int,
        config: ConnectionConfig,
        timeout: float | None = None,
    ) -> Iterator[ConnectionAdapter]:
        pool = self.get_pool(connection_id, config)
        with pool.checkout(timeout=timeout) as adapter:
            yield adapter

    @contextmanager
    def track_query(
        self,
        query_id: str,
        connection_id: int,
        adapter: ConnectionAdapter,
        timeout_s: float | None = None,
        sql_preview: str = "",
    ) -> Iterator[ActiveQuery]:
        effective_timeout = (
            timeout_s if timeout_s is not None else self._default_settings.query_timeout
        )
        entry = ActiveQuery(
            query_id=query_id,
            connection_id=connection_id,
            adapter=adapter,
            started_at=monotonic(),
            timeout_s=effective_timeout,
            sql_preview=sql_preview[:120],
        )
        with self._lock:
            self._active_queries[query_id] = entry
        timer: threading.Timer | None = None
        if effective_timeout > 0:
            timer = threading.Timer(effective_timeout, self._on_query_timeout, args=(query_id,))
            timer.daemon = True
            timer.start()
        try:
            yield entry
        finally:
            if timer is not None:
                timer.cancel()
            with self._lock:
                self._active_queries.pop(query_id, None)
                self._cancelled_queries.discard(query_id)
                self._timed_out_queries.discard(query_id)

    def cancel_query(self, query_id: str) -> bool:
        with self._lock:
            entry = self._active_queries.get(query_id)
            if entry is None:
                return False
            self._cancelled_queries.add(query_id)
        return entry.adapter.cancel()

    def _on_query_timeout(self, query_id: str) -> None:
        with self._lock:
            entry = self._active_queries.get(query_id)
            if entry is None or query_id in self._cancelled_queries:
                return
            self._timed_out_queries.add(query_id)
        entry.adapter.cancel()

    def was_cancelled(self, query_id: str) -> bool:
        with self._lock:
            return query_id in self._cancelled_queries

    def was_timed_out(self, query_id: str) -> bool:
        with self._lock:
            return query_id in self._timed_out_queries

    def list_active_queries(self) -> list[dict[str, object]]:
        now = monotonic()
        with self._lock:
            return [
                {
                    "query_id": q.query_id,
                    "connection_id": q.connection_id,
                    "elapsed_ms": int((now - q.started_at) * 1000),
                    "timeout_ms": int(q.timeout_s * 1000),
                    "sql_preview": q.sql_preview,
                }
                for q in self._active_queries.values()
            ]

    def cancel_hung_queries(self) -> list[str]:
        now = monotonic()
        with self._lock:
            hung = [
                q
                for q in self._active_queries.values()
                if q.timeout_s > 0 and (now - q.started_at) > q.timeout_s
            ]
        cancelled: list[str] = []
        for entry in hung:
            with self._lock:
                self._timed_out_queries.add(entry.query_id)
            if entry.adapter.cancel():
                cancelled.append(entry.query_id)
        return cancelled

    def invalidate(self, connection_id: int) -> None:
        with self._lock:
            pool = self._pools.pop(connection_id, None)
        if pool is not None:
            pool.close()

    def close_all(self) -> None:
        with self._lock:
            pools = list(self._pools.values())
            self._pools.clear()
            self._active_queries.clear()
        for pool in pools:
            pool.close()

    def stats(self) -> dict[str, object]:
        with self._lock:
            return {
                "pools": {cid: pool.stats() for cid, pool in self._pools.items()},
                "active_queries": len(self._active_queries),
            }
