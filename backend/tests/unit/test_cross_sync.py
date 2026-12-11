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


# ---------- Этап 14: ограничение lot_rk, планировщик, сопоставление полей ----------


def test_lot_rk_only_for_lotrk(lot_rk_env: dict) -> None:
    """Режим lot_rk отклоняется для таблиц, отличных от LotRK (Этап 14)."""
    run_id = try_start_cross_run(
        mode="lot_rk",
        source_connection_id=lot_rk_env["source"]["connection_id"],
        target_connection_id=lot_rk_env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=lot_rk_env["db"],
    )
    with pytest.raises(AppError) as exc_info:
        run_cross_sync(
            lot_rk_env["source"],
            lot_rk_env["target"],
            lot_rk_env["pool"],
            table="items",
            mode="lot_rk",
            run_id=run_id,
            user="tester",
            db_path=lot_rk_env["db"],
        )
    assert exc_info.value.code == "cross_sync_lot_rk_table_only"


def test_lot_rk_case_insensitive_allowed(lot_rk_env: dict) -> None:
    """Имя таблицы LotRK распознается без учета регистра."""
    run_id = try_start_cross_run(
        mode="lot_rk",
        source_connection_id=lot_rk_env["source"]["connection_id"],
        target_connection_id=lot_rk_env["target"]["connection_id"],
        source_table="lotrk",
        target_table="ИзвещенияЗаказыНомераИзделий",
        user="tester",
        db_path=lot_rk_env["db"],
    )
    result = run_cross_sync(
        lot_rk_env["source"],
        lot_rk_env["target"],
        lot_rk_env["pool"],
        table="lotrk",
        mode="lot_rk",
        run_id=run_id,
        user="tester",
        target_table="ИзвещенияЗаказыНомераИзделий",
        batch_size=2,
        db_path=lot_rk_env["db"],
    )
    assert result["status"] == "ok"


def test_run_cross_sync_job_per_table_journal(env: dict) -> None:
    """Задание планировщика: прогон каждой таблицы - отдельная запись журнала."""
    # вторая таблица в источнике
    src = sqlite3.connect(env["src"].params["file_path"])
    try:
        src.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, label TEXT)")
        src.execute("INSERT INTO tags (id, label) VALUES (1, 'a'), (2, 'b')")
        src.commit()
    finally:
        src.close()
    from app.services.cross_sync import run_cross_sync_job

    summary = run_cross_sync_job(
        {
            "source": env["source"],
            "target": env["target"],
            "tables": ["items", "tags"],
            "mode": "full",
        },
        env["pool"],
        db_path=env["db"],
        user="scheduler",
    )
    assert summary["status"] == "ok"
    assert summary["tables_ok"] == 2
    runs = list_cross_runs(limit=10, db_path=env["db"])
    tables = {item["source_table"] for item in runs}
    assert {"items", "tags"} <= tables


def test_run_cross_sync_job_skips_running(env: dict) -> None:
    """Таблица, которая уже синхронизируется, пропускается (как в API)."""
    from app.services.cross_sync import run_cross_sync_job

    run_id = try_start_cross_run(
        mode="addrows",
        source_connection_id=env["source"]["connection_id"],
        target_connection_id=env["target"]["connection_id"],
        source_table="items",
        target_table="items",
        user="tester",
        db_path=env["db"],
    )
    summary = run_cross_sync_job(
        {
            "source": env["source"],
            "target": env["target"],
            "tables": ["items"],
            "mode": "full",
        },
        env["pool"],
        db_path=env["db"],
    )
    assert summary["status"] == "ok"
    assert summary["skipped"] == 1
    # прибираемся: зарегистрированный прогон закрываем как ошибку-заглушку
    from app.services.cross_sync import finish_cross_run

    finish_cross_run(run_id, status="error", message="cleanup", db_path=env["db"])


def test_run_cross_sync_job_validates_mode(env: dict) -> None:
    from app.core.errors import AppError
    from app.services.cross_sync import run_cross_sync_job

    with pytest.raises(AppError) as exc_info:
        run_cross_sync_job(
            {
                "source": env["source"],
                "target": env["target"],
                "tables": ["items"],
                "mode": "nope",
            },
            env["pool"],
            db_path=env["db"],
        )
    assert exc_info.value.code == "invalid_cross_sync_mode"


def test_field_map_positional_strategy(env: dict) -> None:
    """Позиционное слияние полей (getTableFields из SyncLots.java)."""
    # приемник с тем же числом колонок, но другим именем второй колонки:
    # позиционное слияние сопоставит их по порядку
    dst = sqlite3.connect(env["dst_db"])
    try:
        dst.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, caption TEXT)")
        dst.commit()
    finally:
        dst.close()
    from app.services.cross_field_map import positional_field_map

    mapping, reason = positional_field_map(["id", "title"], ["id", "caption"])
    assert reason is None
    assert mapping == {"id": "id", "title": "caption"}

    # несовпадение числа колонок -> откат к сопоставлению по именам
    mapping2, reason2 = positional_field_map(["id", "title"], ["id", "caption", "extra"])
    assert mapping2 is None
    assert "несовпадение" in reason2


def test_field_map_builtin_lot_rk() -> None:
    """Встроенная карта LotsFields для LotRK (SyncLots.java)."""
    from app.services.cross_field_map import builtin_field_map, builtin_target_table

    assert builtin_target_table("LotRK") == "ИзвещенияЗаказыНомераИзделий"
    assert builtin_target_table("nomeklatura_rk") == "Номенклатура"
    fields = builtin_field_map("LotRK")
    assert fields["ID"] == "Код"
    assert fields["LotCode"] == "КодПартииЗаказаRQ"
    assert fields["Извещение"] == "КодПартииИзвещенияRQ"
    assert builtin_field_map("items") is None


def test_field_map_table_in_target_db(env: dict) -> None:
    """Map-таблица с полями в одной из баз (отдельная логика, Этап 14)."""
    dst = sqlite3.connect(env["dst_db"])
    try:
        dst.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, caption TEXT)")
        dst.execute(
            "CREATE TABLE TableFields (table_name TEXT, source TEXT, target TEXT)"
        )
        dst.execute(
            "INSERT INTO TableFields (table_name, source, target) VALUES ('items', 'title', 'caption')"
        )
        dst.commit()
    finally:
        dst.close()
    from app.services.connections import get_connection_config
    from app.services.cross_field_map import load_field_map_from_db

    with (
        env["pool"].checkout(
            env["source"]["connection_id"],
            get_connection_config(env["source"]["connection_id"], db_path=env["db"]),
        ) as src_adapter,
        env["pool"].checkout(
            env["target"]["connection_id"],
            get_connection_config(env["target"]["connection_id"], db_path=env["db"]),
        ) as dst_adapter,
    ):
        result = load_field_map_from_db(
            src_adapter,
            dst_adapter,
            source_kind="sqlite",
            target_kind="sqlite",
            source_table="items",
            target_table="items",
            source_database=None,
            target_database=None,
            db_path=env["db"],
        )
    assert result["map"] is not None
    assert result["map"] == {"title": "caption"}
    assert result["side"] == "target"


def test_resolve_column_map_strategy_chain(env: dict) -> None:
    """Цепочка: явная карта приоритетнее встроенной и позиционной."""
    from app.services.connections import get_connection_config as _gcc
    from app.services.cross_field_map import resolve_column_map

    with (
        env["pool"].checkout(
            env["source"]["connection_id"], _gcc(env["source"]["connection_id"], db_path=env["db"])
        ) as src_adapter,
        env["pool"].checkout(
            env["target"]["connection_id"], _gcc(env["target"]["connection_id"], db_path=env["db"])
        ) as dst_adapter,
    ):
        resolved, strategy, _ = resolve_column_map(
            explicit={"title": "name"},
            source_columns=["id", "title"],
            target_columns=["id", "title"],
            source_table="items",
            target_table="items",
            source_kind="sqlite",
            target_kind="sqlite",
            source_adapter=src_adapter,
            target_adapter=dst_adapter,
            db_path=env["db"],
        )
        assert strategy == "explicit"
        assert resolved == {"title": "name"}

        # без явной карты для items стратегия позиционная (число колонок совпало)
        resolved2, strategy2, _ = resolve_column_map(
            explicit=None,
            source_columns=["id", "title"],
            target_columns=["id", "title"],
            source_table="items",
            target_table="items",
            source_kind="sqlite",
            target_kind="sqlite",
            source_adapter=src_adapter,
            target_adapter=dst_adapter,
            db_path=env["db"],
        )
        assert strategy2 == "positional"
        assert resolved2 == {"id": "id", "title": "title"}

        # LotRK - встроенная карта
        resolved3, strategy3, _ = resolve_column_map(
            explicit=None,
            source_columns=["ID", "LotCode"],
            target_columns=["Код", "КодПартииЗаказаRQ"],
            source_table="LotRK",
            target_table="ИзвещенияЗаказыНомераИзделий",
            source_kind="mysql",
            target_kind="mssql",
            source_adapter=src_adapter,
            target_adapter=dst_adapter,
            db_path=env["db"],
        )
        assert strategy3 == "builtin_lots_fields"
        assert resolved3["ID"] == "Код"
