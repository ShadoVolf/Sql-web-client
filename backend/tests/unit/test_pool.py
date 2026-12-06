"""Тесты пула соединений: лимиты, pre_ping, переподключение и отмена зависших запросов (P1.6)."""

import threading
import time
from pathlib import Path

import pytest

from app.db.adapters import ConnectionConfig, create_adapter
from app.services.pool import ConnectionPoolManager, PoolExhaustedError, PoolSettings


def test_pool_reuses_and_reconnects_on_dead_ping(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[object] = []
    real_create = create_adapter

    def _spy_create(cfg: ConnectionConfig):
        adapter = real_create(cfg)
        created.append(adapter)
        return adapter

    monkeypatch.setattr("app.services.pool.create_adapter", _spy_create)

    db_file = tmp_path / "pool.db"
    cfg = ConnectionConfig(kind="sqlite", file_path=str(db_file))
    mgr = ConnectionPoolManager(PoolSettings(max_size=2, acquire_timeout=1.0))

    with mgr.checkout(1, cfg) as conn1:
        conn1.execute("CREATE TABLE t (id INT)")
        assert len(created) == 1

    # Повторный checkout переиспользует живое соединение
    with mgr.checkout(1, cfg) as conn2:
        assert conn2 is created[0]
        assert len(created) == 1

    # Имитируем обрыв соединения перед следующим checkout (pre_ping вернет False)
    created[0].close()  # type: ignore[attr-defined]
    with mgr.checkout(1, cfg) as conn3:
        assert conn3 is not created[0]
        assert len(created) == 2
        assert conn3.ping() is True

    mgr.close_all()


def test_pool_respects_max_size_and_acquire_timeout(tmp_path: Path) -> None:
    cfg = ConnectionConfig(kind="sqlite", file_path=str(tmp_path / "limit.db"))
    mgr = ConnectionPoolManager(PoolSettings(max_size=1, acquire_timeout=0.15))

    pool = mgr.get_pool(1, cfg)
    c1 = pool.acquire()
    try:
        with pytest.raises(PoolExhaustedError):
            pool.acquire(timeout=0.1)
    finally:
        pool.release(c1)

    # После возврата соединение снова доступно
    with mgr.checkout(1, cfg) as c2:
        assert c2.ping() is True

    mgr.close_all()


def test_pool_cancels_hung_queries(tmp_path: Path) -> None:
    cfg = ConnectionConfig(kind="sqlite", file_path=str(tmp_path / "hung.db"))
    mgr = ConnectionPoolManager(PoolSettings(max_size=2, query_timeout=0.05))

    cancelled_flag = threading.Event()

    with mgr.checkout(1, cfg) as conn:
        orig_cancel = conn.cancel

        def _spy_cancel() -> bool:
            cancelled_flag.set()
            return orig_cancel()

        conn.cancel = _spy_cancel  # type: ignore[method-assign]
        with mgr.track_query("q-1", 1, conn, timeout_s=0.02, sql_preview="SELECT 1"):
            time.sleep(0.05)
            cancelled_ids = mgr.cancel_hung_queries()
            assert cancelled_ids == ["q-1"]
            assert cancelled_flag.is_set()

    mgr.close_all()
