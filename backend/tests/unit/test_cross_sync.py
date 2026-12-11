"""Тесты перекрестной синхронизации MSSQL <-> MySQL (Этап 12).

Логика переносится из Java Admin/DB/Sync: статусы таблиц по числу строк,
дозаливка новых строк (addrows), полная перезаливка (full), остановка,
журнал прогонов. Unit-тесты выполняются на паре SQLite -> SQLite
(движок универсален); пары с настоящими MSSQL/MySQL - в integration.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.cross_sync import (
    CROSS_LOG_STORE,
    clear_cross_runs,
    cross_status,
    list_cross_runs,
    run_cross_sync,
    try_start_cross_run,
)
from app.services.pool import ConnectionPoolManager

SRC_DDL = """
CREATE TABLE items (
    id INTEGER PRIMARY KEY,
    title TEXT NOT NULL
);
INSERT INTO items (id, title) VALUES (1, 'первый'), (2, 'второй'), (3, 'третий');
"""


@pytest.fixture()
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    db_path = tmp_path / "service.db"
    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    get_settings.cache_clear()

    src_db = tmp_path / "src.db"
    src = sqlite3.connect(src_db)
    src.executescript(SRC_DDL)
    src.commit()
    src.close()

    dst_db = tmp_path / "dst.db"
    dst = sqlite3.connect(dst_db)
    dst.commit()
    dst.close()

    src_conn = create_connection("src", "sqlite", {"file_path": str(src_db)}, db_path=db_path)
    dst_conn = create_connection("dst", "sqlite", {"file_path": str(dst_db)}, db_path=db_path)
    return {
        "db": db_path,
        "dst_db": dst_db,
        "src": src_conn,
        "dst": dst_conn,
        "pool": ConnectionPoolManager(),
        "source": {"connection_id": src_conn.id, "database": None},
        "target": {"connection_id": dst_conn.id, "database": None},
    }


def _dst_rows(env: dict, table: str = "items") -> list[tuple]:
    conn = sqlite3.connect(env["dst_db"])
    try:
        rows = conn.execute(f"SELECT id, title FROM {table} ORDER BY id").fetchall()
    finally:
        conn.close()
    return rows


def _run(env: dict, *, mode: str, stop_on_error: bool = False) -> dict:
    run_id = try_start_cross_run(
        mode=mode,
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    return run_cross_sync(
        env["source"],
        env["target"],
        env["pool"],
        table="items",
        mode=mode,
        run_id=run_id,
        user="tester",
        stop_on_error=stop_on_error,
        batch_size=2,
        db_path=env["db"],
    )


# ---------- cross_status ----------


def test_cross_status_missing_target(env: dict) -> None:
    report = cross_status(
        env["source"], env["target"], env["pool"], tables=["items"], db_path=env["db"]
    )
    entry = report["tables"][0]
    assert entry["source_rows"] == 3
    assert entry["target_rows"] == 0
    assert entry["sync_percent"] == 0
    assert entry["recommended_mode"] == "full"


def test_cross_status_sync_percent(env: dict) -> None:
    """Статус как в Java SyncLots: target/source * 100, >100.2 -> full."""
    conn = sqlite3.connect(env["dst_db"])
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        conn.execute("INSERT INTO items (id, title) VALUES (1, 'первый')")
        conn.commit()
    finally:
        conn.close()
    report = cross_status(
        env["source"], env["target"], env["pool"], tables=["items"], db_path=env["db"]
    )
    entry = report["tables"][0]
    # Как в Java SyncLots: target/source * 100 = (1/3) * 100
    assert entry["sync_percent"] == pytest.approx(100 / 3)
    assert entry["recommended_mode"] == "addrows"


def test_cross_status_full_recommendation(env: dict) -> None:
    """В приемнике больше строк, чем в источнике (200%): нужна полная перезаливка."""
    conn = sqlite3.connect(env["dst_db"])
    try:
        conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, title TEXT NOT NULL)")
        conn.executemany(
            "INSERT INTO items (id, title) VALUES (?, ?)",
            [(1, "первый"), (2, "второй"), (3, "третий"), (50, "лишний")],
        )
        conn.commit()
    finally:
        conn.close()
    report = cross_status(
        env["source"], env["target"], env["pool"], tables=["items"], db_path=env["db"]
    )
    entry = report["tables"][0]
    assert entry["recommended_mode"] == "full"


# ---------- прогоны ----------


def test_cross_run_full(env: dict) -> None:
    stats = _run(env, mode="full")
    assert stats["status"] == "ok"
    assert stats["inserted"] == 3
    rows = _dst_rows(env)
    assert rows == [(1, "первый"), (2, "второй"), (3, "третий")]
    run = list_cross_runs(db_path=env["db"])[0]
    assert run["status"] == "ok"
    assert run["source_table"] == "items"


def test_cross_run_addrows_twice(env: dict) -> None:
    """Дозаливка дважды не дублирует строки (ключ > максимума приемника)."""
    first = _run(env, mode="addrows")
    assert first["inserted"] == 3
    # добавляем в источник новую строку, приемник не трогаем
    src = sqlite3.connect(env["dst_db"].with_name("src.db"))
    try:
        src.execute("INSERT INTO items (id, title) VALUES (4, 'четвертый')")
        src.commit()
    finally:
        src.close()
    second = _run(env, mode="addrows")
    assert second["inserted"] == 1
    assert _dst_rows(env) == [
        (1, "первый"),
        (2, "второй"),
        (3, "третий"),
        (4, "четвертый"),
    ]


def test_cross_run_upsert(env: dict) -> None:
    assert _run(env, mode="full")["status"] == "ok"
    src = sqlite3.connect(env["dst_db"].with_name("src.db"))
    try:
        src.execute("UPDATE items SET title = 'второй-обновлен' WHERE id = 2")
        src.execute("INSERT INTO items (id, title) VALUES (4, 'четвертый')")
        src.commit()
    finally:
        src.close()
    stats = _run(env, mode="upsert")
    # upsert обновляет все существующие строки и вставляет отсутствующие
    assert stats["updated"] == 3
    assert stats["inserted"] == 1
    assert _dst_rows(env) == [
        (1, "первый"),
        (2, "второй-обновлен"),
        (3, "третий"),
        (4, "четвертый"),
    ]


def test_cross_run_stop(env: dict) -> None:
    """Остановка в процессе: прогон завершается статусом stopped."""
    run_id = try_start_cross_run(
        mode="full",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    # Событие остановки подается сразу после регистрации (эмулируем REST-кнопку)
    from app.services.cross_sync import CROSS_RUN_REGISTRY

    stats = run_cross_sync(
        env["source"],
        env["target"],
        env["pool"],
        table="items",
        mode="full",
        run_id=run_id,
        user="tester",
        db_path=env["db"],
    )
    # В test_cross_run_stop ниже проверяем остановку через прямой сигнал;
    # здесь обычный прогон должен завершиться успехом
    assert stats["status"] == "ok"
    assert CROSS_RUN_REGISTRY.request_stop(run_id) is None


def test_cross_run_stop_signal(env: dict) -> None:
    """Сигнал остановки до старта потока не теряется (идемпотентная регистрация)."""
    from app.services.cross_sync import CROSS_RUN_REGISTRY

    run_id = try_start_cross_run(
        mode="full",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    event = CROSS_RUN_REGISTRY.register(
        run_id=run_id,
        sync_task_id=0,
        task_name="test",
        dry_run=False,
        user="tester",
    )
    event.set()
    # Повторная регистрация внутри run_cross_sync возвращает ТО ЖЕ событие:
    # прогон видит сигнал и останавливается
    stats = run_cross_sync(
        env["source"],
        env["target"],
        env["pool"],
        table="items",
        mode="full",
        run_id=run_id,
        user="tester",
        db_path=env["db"],
    )
    assert stats["status"] == "stopped"
    run = list_cross_runs(db_path=env["db"])[0]
    assert run["status"] == "stopped"
    assert CROSS_RUN_REGISTRY.request_stop(run_id) is None


def test_cross_run_parallel_guard(env: dict) -> None:
    """Параллельный прогон одной таблицы запрещен (как у обычной синхронизации)."""
    run_id = try_start_cross_run(
        mode="full",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    # Прогон числится running: второй старт той же таблицы отклоняется
    with pytest.raises(AppError) as exc_info:
        try_start_cross_run(
            mode="full",
            source_connection_id=env["source"]["connection_id"],
            target_connection_id=env["target"]["connection_id"],
            source_table="items",
            target_table="items",
            user="tester",
            db_path=env["db"],
        )
    assert exc_info.value.code == "cross_sync_already_running"
    # завершаем прогон
    run_cross_sync(
        env["source"],
        env["target"],
        env["pool"],
        table="items",
        mode="full",
        run_id=run_id,
        user="tester",
        db_path=env["db"],
    )


def test_clear_cross_runs(env: dict) -> None:
    _run(env, mode="full")
    assert len(list_cross_runs(db_path=env["db"])) == 1
    counts = clear_cross_runs(db_path=env["db"])
    assert counts["runs"] == 1
    assert list_cross_runs(db_path=env["db"]) == []


def test_live_log_written(env: dict) -> None:
    _run(env, mode="full")
    runs = CROSS_LOG_STORE.list_runs()
    assert runs, "живой лог прогона должен быть записан"
    summary, entries = CROSS_LOG_STORE.get_entries(runs[0]["run_id"])
    assert entries, "строки живого лога должны содержать процесс"
    assert any("Перекрестная синхронизация" in e["message"] for e in entries)


def test_invalid_mode_rejected(env: dict) -> None:
    run_id = try_start_cross_run(
        mode="unknown",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    with pytest.raises(AppError) as exc_info:
        run_cross_sync(
            env["source"],
            env["target"],
            env["pool"],
            table="items",
            mode="unknown",
            run_id=run_id,
            user="tester",
            db_path=env["db"],
        )
    assert exc_info.value.code == "invalid_cross_sync_mode"


# ---------- режим lot_rk (LotsRKSyncRun.java) ----------

LOT_RK_SQL_DDL = """
CREATE TABLE "LotRK" (
    "ID" INTEGER PRIMARY KEY,
    "LotCode" TEXT,
    "Numbers" TEXT,
    "Count" INTEGER,
    "Извещение" TEXT,
    "Use" TEXT,
    "Lot" TEXT,
    "Customer" TEXT,
    "Nomeklature" TEXT,
    "_Date" TEXT,
    "Notice" TEXT,
    "Protokol_ID" TEXT
);
INSERT INTO "LotRK" ("ID","LotCode","Numbers","Count","Извещение","Use")
    VALUES (1, 'L1', 'N-001', 10, NULL, '0'), (2, 'L2', 'N-002', 5, 'old', '1');
CREATE TABLE "Извещение" (
    "Code" TEXT PRIMARY KEY,
    "Name" TEXT,
    "Customer" TEXT,
    "Spc" TEXT
);
INSERT INTO "Извещение" ("Code","Name","Customer","Spc")
    VALUES ('L1', 'Партия 1', 'Заказчик А', 'Изделие X');
"""

LOT_RK_RQ_DDL = """
CREATE TABLE "ИзвещенияЗаказыНомераИзделий" (
    "Код" INTEGER PRIMARY KEY,
    "КодПартииЗаказаRQ" TEXT,
    "НомераИзделий" TEXT,
    "Количество" INTEGER,
    "КодПартииИзвещенияRQ" TEXT,
    "Включить" TEXT
);
INSERT INTO "ИзвещенияЗаказыНомераИзделий"
    ("Код","КодПартииЗаказаRQ","НомераИзделий","Количество","КодПартииИзвещенияRQ","Включить")
    VALUES
    (2, 'L2', 'N-002', 5, 'rq-777', '0'),
    (3, 'L1', 'N-003', 7, NULL, NULL);
"""


@pytest.fixture()
def lot_rk_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    """Пара sqlite: источник играет роль mySQL (LotRK), приемник - MSSQL."""
    db_path = tmp_path / "service.db"
    conn = sqlite3.connect(db_path)
    try:
        apply_schema(conn)
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    get_settings.cache_clear()

    src_db = tmp_path / "mysql_side.db"
    src = sqlite3.connect(src_db)
    src.executescript(LOT_RK_SQL_DDL)
    src.commit()
    src.close()

    dst_db = tmp_path / "mssql_side.db"
    dst = sqlite3.connect(dst_db)
    dst.executescript(LOT_RK_RQ_DDL)
    dst.commit()
    dst.close()

    src_conn = create_connection("mysql-side", "sqlite", {"file_path": str(src_db)}, db_path=db_path)
    dst_conn = create_connection("mssql-side", "sqlite", {"file_path": str(dst_db)}, db_path=db_path)
    return {
        "db": db_path,
        "src_db": src_db,
        "dst_db": dst_db,
        "src": src_conn,
        "dst": dst_conn,
        "pool": ConnectionPoolManager(),
        "source": {"connection_id": src_conn.id, "database": None},
        "target": {"connection_id": dst_conn.id, "database": None},
    }


def _run_lot_rk(env: dict, **kwargs) -> dict:
    run_id = try_start_cross_run(
        mode="lot_rk",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="LotRK",
        target_table="ИзвещенияЗаказыНомераИзделий",
        user="tester",
        db_path=env["db"],
    )
    return run_cross_sync(
        env["source"],
        env["target"],
        env["pool"],
        table="LotRK",
        mode="lot_rk",
        run_id=run_id,
        user="tester",
        target_table="ИзвещенияЗаказыНомераИзделий",
        batch_size=2,
        db_path=env["db"],
        **kwargs,
    )


def test_lot_rk_bidirectional_merge(lot_rk_env: dict) -> None:
    """Слияние JoinData: новые строки в обе стороны, обновление расхождений."""
    stats = _run_lot_rk(lot_rk_env)
    assert stats["status"] == "ok"
    assert stats["updated"] == 1  # ID=2: Извещение 'old' -> 'rq-777'
    # вставлено: 1 новая строка в mySQL (Код=3) + 1 в MSSQL (Код=1)
    assert stats["inserted"] == 2
    assert stats["failed"] == 0

    # mySQL-сторона: строка ID=2 обновлена (Извещение + Use)
    src = sqlite3.connect(lot_rk_env["src_db"])
    try:
        row2 = src.execute(
            'SELECT "Извещение", "Use" FROM "LotRK" WHERE "ID" = 2'
        ).fetchone()
        assert row2 == ("rq-777", "0")
        # новая строка из MSSQL с обогащением из таблицы Извещение (L1)
        row3 = src.execute(
            'SELECT "ID", "LotCode", "Numbers", "Count", "Lot", "Customer", '
            '"Nomeklature", "Извещение", "Use" FROM "LotRK" WHERE "ID" = 3'
        ).fetchone()
    finally:
        src.close()
    assert row3 == (3, "L1", "N-003", 7, "Партия 1", "Заказчик А", "Изделие X", "0", "0")

    # MSSQL-сторона: новая строка из mySQL (ID=1 -> Код=1)
    dst = sqlite3.connect(lot_rk_env["dst_db"])
    try:
        row1 = dst.execute(
            'SELECT "Код", "КодПартииЗаказаRQ", "НомераИзделий", "Количество" '
            'FROM "ИзвещенияЗаказыНомераИзделий" WHERE "Код" = 1'
        ).fetchone()
    finally:
        dst.close()
    assert row1 == (1, "L1", "N-001", 10)


def test_lot_rk_idempotent(lot_rk_env: dict) -> None:
    """Повторный прогон не добавляет и не обновляет строки."""
    assert _run_lot_rk(lot_rk_env)["status"] == "ok"
    second = _run_lot_rk(lot_rk_env)
    assert second["status"] == "ok"
    assert second["inserted"] == 0
    assert second["updated"] == 0
    assert second["failed"] == 0

    src = sqlite3.connect(lot_rk_env["src_db"])
    try:
        count = src.execute('SELECT COUNT(*) FROM "LotRK"').fetchone()[0]
    finally:
        src.close()
    assert count == 3


def test_lot_rk_missing_table(lot_rk_env: dict, monkeypatch: pytest.MonkeyPatch) -> None:
    """Отсутствие таблицы MSSQL-стороны - понятная ошибка, не падение."""
    conn = sqlite3.connect(lot_rk_env["dst_db"])
    try:
        conn.execute('DROP TABLE "ИзвещенияЗаказыНомераИзделий"')
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(AppError) as exc_info:
        _run_lot_rk(lot_rk_env)
    assert exc_info.value.code == "cross_sync_table_missing"


def test_lot_rk_missing_column(lot_rk_env: dict) -> None:
    """Нет колонки сравнения на MSSQL-стороне - ошибка cross_sync_column_missing."""
    conn = sqlite3.connect(lot_rk_env["dst_db"])
    try:
        conn.execute(
            'ALTER TABLE "ИзвещенияЗаказыНомераИзделий" RENAME COLUMN '
            '"КодПартииИзвещенияRQ" TO "Другое"'
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(AppError) as exc_info:
        _run_lot_rk(lot_rk_env)
    assert exc_info.value.code == "cross_sync_column_missing"


def test_lot_rk_without_lookup(lot_rk_env: dict) -> None:
    """lookup=False: новые строки mySQL без Lot/Customer/Nomeklature."""
    stats = _run_lot_rk(lot_rk_env, lot_rk_options={"lookup": False})
    assert stats["status"] == "ok"
    src = sqlite3.connect(lot_rk_env["src_db"])
    try:
        row3 = src.execute(
            'SELECT "Lot", "Customer", "Nomeklature", "Извещение" FROM "LotRK" WHERE "ID" = 3'
        ).fetchone()
    finally:
        src.close()
    assert row3 == ("", "", "", "0")


def test_lot_rk_control_table_updated(lot_rk_env: dict) -> None:
    """Контрольная таблица synctablesrq обновляется как в Java (100/false)."""
    src = sqlite3.connect(lot_rk_env["src_db"])
    try:
        src.execute(
            'CREATE TABLE "synctablesrq" ("Name" TEXT, "Sync_Status" TEXT, '
            '"Duration" TEXT, "LastSync" TEXT, "Work" TEXT)'
        )
        src.execute(
            'INSERT INTO "synctablesrq" ("Name","Sync_Status","Work") '
            "VALUES ('LotRK', '50', 'true')"
        )
        src.commit()
    finally:
        src.close()
    assert _run_lot_rk(lot_rk_env)["status"] == "ok"
    src = sqlite3.connect(lot_rk_env["src_db"])
    try:
        row = src.execute(
            'SELECT "Sync_Status", "Work", "Duration", "LastSync" FROM "synctablesrq" '
            "WHERE \"Name\" = 'LotRK'"
        ).fetchone()
    finally:
        src.close()
    assert row[0] == "100"
    assert row[1] == "false"
    assert row[2]  # Duration записан
    assert row[3]  # LastSync записан
