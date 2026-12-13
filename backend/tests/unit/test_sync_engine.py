"""Тесты движка синхронизации: режимы, структуры, автосоздание, dry run (P6.2-P6.7, P6.13, P6.14).

Матрица пар источников в unit-тестах покрывается парами SQLite -> SQLite и
DBF -> SQLite; пары с MySQL, MSSQL и Db2 требуют Docker-контейнеров и
проверяются в tests/integration/test_sync_integration.py.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import dbf
import pytest

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.adapters.base import ColumnInfo
from app.db.init_db import apply_schema
from app.services.connections import create_connection
from app.services.job_runner import run_job_once
from app.services.jobs import create_job
from app.services.pool import ConnectionPoolManager
from app.services.sync_convert import convert_value, family_of
from app.services.sync_engine import (
    ColumnPair,
    ResolvedEndpoint,
    SyncMapping,
    apply_column_type_fixes,
    column_type_fixes,
    compare_sync_task,
    run_sync,
)
from app.services.sync_runs import list_sync_details, list_sync_runs
from app.services.sync_tasks import create_sync_task, get_sync_task, set_sync_task_enabled

SRC_DDL = """
CREATE TABLE users (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    score REAL,
    created_at TEXT
);
INSERT INTO users (id, name, active, score, created_at) VALUES
    (1, 'Анна', 1, 10.5, '2025-01-01T10:00:00'),
    (2, 'Борис', 0, 20.0, '2025-02-01 11:30:00'),
    (3, 'Вера', 1, NULL, '2025-03-05');
"""

DST_DDL = """
CREATE TABLE clients (
    id INTEGER PRIMARY KEY,
    title TEXT,
    active INTEGER,
    score REAL,
    created_at TEXT
);
INSERT INTO clients (id, title) VALUES (2, 'Старое имя'), (99, 'Лишний');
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
    dst.executescript(DST_DDL)
    dst.commit()
    dst.close()

    src_conn = create_connection("src", "sqlite", {"file_path": str(src_db)}, db_path=db_path)
    dst_conn = create_connection("dst", "sqlite", {"file_path": str(dst_db)}, db_path=db_path)
    return {
        "db": db_path,
        "src_db": src_db,
        "dst_db": dst_db,
        "src": src_conn,
        "dst": dst_conn,
        "pool": ConnectionPoolManager(),
    }


COLUMN_MAP = {
    "id": "id",
    "name": "title",
    "active": "active",
    "score": "score",
    "created_at": "created_at",
}


def _make_task(env: dict, **overrides) -> object:
    params = {
        "name": "sync-test",
        "source": {"connection_id": env["src"].id, "database": None, "table": "users"},
        "target": {"connection_id": env["dst"].id, "database": None, "table": "clients"},
        "mode": "upsert",
        "key_columns": ["id"],
        "column_map": COLUMN_MAP,
        "db_path": env["db"],
    }
    params.update(overrides)
    return create_sync_task(**params)


def _dst_rows(env: dict, sql: str = "SELECT id, title, active, score FROM clients ORDER BY id"):
    conn = sqlite3.connect(env["dst_db"])
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def _run(env: dict, task, **kwargs):
    return run_sync(
        get_sync_task(task.id, db_path=env["db"]), env["pool"], db_path=env["db"], **kwargs
    )


# ---------- P6.5 upsert ----------


def test_upsert_updates_existing_and_inserts_missing(env: dict) -> None:
    task = _make_task(env)
    stats = _run(env, task)
    assert stats["kind"] == "sync"
    assert stats["status"] == "ok"
    assert stats["inserted"] == 2  # id 1 и 3
    assert stats["updated"] == 1  # id 2 получил новое имя
    assert stats["failed"] == 0
    assert _dst_rows(env) == [
        (1, "Анна", 1, 10.5),
        (2, "Борис", 0, 20.0),
        (3, "Вера", 1, None),
        (99, "Лишний", None, None),
    ]
    # строка приемника без ключа источника не удаляется
    assert stats["deleted"] == 0


def test_upsert_idempotent(env: dict) -> None:
    task = _make_task(env)
    first = _run(env, task)
    second = _run(env, task)
    assert first["inserted"] == 2
    assert second["inserted"] == 0
    assert second["updated"] == 3


# ---------- P6.6 insert_missing ----------


def test_insert_missing_only_inserts(env: dict) -> None:
    task = _make_task(env, mode="insert_missing")
    stats = _run(env, task)
    assert stats["inserted"] == 2
    assert stats["unchanged"] == 1  # id 2 уже был
    # имя существующей строки не тронуто
    assert (2, "Старое имя") in _dst_rows(env, "SELECT id, title FROM clients WHERE id = 2")


# ---------- P6.7 track_changes ----------


def test_track_changes_checksum_detects_changes(env: dict) -> None:
    warmup = _make_task(env, mode="upsert")
    _run(env, warmup)  # выравниваем приемник
    task = _make_task(env, mode="track_changes", name="track")

    first = _run(env, task)
    assert first["inserted"] == 0
    assert first["updated"] == 0
    assert first["unchanged"] == 3
    assert first["target_only"] == 1  # строка 99 есть только в приемнике

    # меняем одну строку источника
    src = sqlite3.connect(env["src_db"])
    src.execute("UPDATE users SET score = 99.0 WHERE id = 3")
    src.commit()
    src.close()

    second = _run(env, task)
    assert second["updated"] == 1
    assert second["unchanged"] == 2

    # журнал по строкам: обновление с перечнем измененных колонок (P6.7)
    details = list_sync_details(second["run_id"], action="update", db_path=env["db"])
    assert len(details) == 1
    assert details[0]["row_key"] == "[3]"
    assert "score" in (details[0]["message"] or "")

    # target_only попадает в журнал предупреждением
    warnings = list_sync_details(second["run_id"], level="warning", db_path=env["db"])
    assert any(item["action"] == "target_only" for item in warnings)


def test_track_changes_mod_column(env: dict) -> None:
    # пересоздаем источник с колонкой модификации
    src = sqlite3.connect(env["src_db"])
    src.execute("ALTER TABLE users ADD COLUMN updated_at TEXT")
    src.execute("UPDATE users SET updated_at = '2025-06-01T00:00:00'")
    src.commit()
    src.close()
    dst = sqlite3.connect(env["dst_db"])
    dst.execute("ALTER TABLE clients ADD COLUMN updated_at TEXT")
    dst.execute("UPDATE clients SET updated_at = '2025-05-01T00:00:00'")
    dst.commit()
    dst.close()

    column_map = {**COLUMN_MAP, "updated_at": "updated_at"}
    task = _make_task(
        env,
        mode="track_changes",
        name="track-mod",
        column_map=column_map,
        options={"change_detection": "mod_column", "mod_column": "updated_at"},
    )
    stats = _run(env, task)
    assert stats["inserted"] == 2  # id 1 и 3 появились в приемнике
    assert stats["updated"] == 1  # id 2: источник новее по updated_at
    assert stats["unchanged"] == 0

    # повторный прогон: приемник уже актуален
    stats2 = _run(env, task)
    assert stats2["updated"] == 0
    assert stats2["unchanged"] == 3


def test_track_changes_key_not_first_in_map(env: dict) -> None:
    """Порядок колонок контрольной суммы совпадает на стороне источника и приемника.

    Раньше приемник сканировался в порядке «ключи, затем остальные», а сумма
    источника считалась по порядку карты: если ключ стоял в карте не первым,
    суммы одних и тех же строк не совпадали и track_changes обновлял все
    строки при каждом прогоне.
    """
    warmup = _make_task(env, mode="upsert")
    _run(env, warmup)  # выравниваем приемник
    # ключ id стоит в карте НЕ первым
    reordered = {"name": "title", "active": "active", "score": "score", "id": "id"}
    task = _make_task(
        env,
        mode="track_changes",
        name="track-reordered",
        column_map=reordered,
    )
    first = _run(env, task)
    assert first["inserted"] == 0
    assert first["updated"] == 0
    assert first["unchanged"] == 3
    second = _run(env, task)
    assert second["updated"] == 0
    assert second["unchanged"] == 3


# ---------- P6.4 replace ----------


def test_replace_transactional_replacement(env: dict) -> None:
    task = _make_task(env, mode="replace")
    stats = _run(env, task)
    assert stats["deleted"] == 2  # исходные строки приемника 2 и 99
    assert stats["inserted"] == 3
    rows = _dst_rows(env)
    assert [row[0] for row in rows] == [1, 2, 3]  # строка 99 удалена


def test_replace_rolls_back_on_error(env: dict) -> None:
    # score у приемника NOT NULL, у источника id=3 score NULL: вставка падает
    dst = sqlite3.connect(env["dst_db"])
    dst.executescript("""
        DROP TABLE clients;
        CREATE TABLE clients (
            id INTEGER PRIMARY KEY,
            title TEXT NOT NULL,
            active INTEGER,
            score REAL NOT NULL,
            created_at TEXT
        );
        INSERT INTO clients (id, title, score) VALUES (1, 'старая', 1.0), (2, 'строка', 2.0);
        """)
    dst.commit()
    dst.close()

    task = _make_task(env, mode="replace")
    from app.db.adapters.base import QueryExecutionError

    with pytest.raises(QueryExecutionError):
        _run(env, task)

    # транзакция откатилась целиком: приемник не изменился (P6.4)
    assert _dst_rows(env, "SELECT id, title FROM clients ORDER BY id") == [
        (1, "старая"),
        (2, "строка"),
    ]


def test_replace_conversion_failure_aborts_and_keeps_target(env: dict) -> None:
    # источник хранит flag=7 (не логическое), приемник - BOOLEAN: строка не
    # приводится. Полная замена должна откатиться ЦЕЛИКОМ, иначе DELETE
    # зафиксируется, вставки пропустятся и приемник потеряет данные
    src = sqlite3.connect(env["src_db"])
    src.execute("ALTER TABLE users ADD COLUMN flag INTEGER")
    src.execute("UPDATE users SET flag = 7")
    src.commit()
    src.close()
    dst = sqlite3.connect(env["dst_db"])
    dst.execute("ALTER TABLE clients ADD COLUMN flag BOOLEAN")
    dst.commit()
    dst.close()

    task = _make_task(
        env,
        mode="replace",
        column_map={"id": "id", "name": "title", "flag": "flag"},
    )
    with pytest.raises(AppError) as err:
        _run(env, task)
    assert err.value.code == "sync_row_conversion_failed"

    # приемник не тронут: ни удаления, ни вставки
    assert _dst_rows(env, "SELECT id, title FROM clients ORDER BY id") == [
        (2, "Старое имя"),
        (99, "Лишний"),
    ]
    assert _dst_rows(env, "SELECT COUNT(*) FROM clients")[0][0] == 2


# ---------- P6.3 автосоздание колонок ----------


def test_auto_add_missing_columns(env: dict) -> None:
    dst = sqlite3.connect(env["dst_db"])
    dst.execute("ALTER TABLE clients DROP COLUMN created_at")
    dst.commit()
    dst.close()

    task = _make_task(env)
    stats = _run(env, task)
    assert stats["added_columns"] == ["created_at"]

    # колонка создана с типом по маппингу и заполнена данными
    rows = _dst_rows(env, "SELECT id, created_at FROM clients WHERE id = 1")
    assert rows[0][1] == "2025-01-01T10:00:00"


def test_auto_add_disabled_fails_with_clear_error(env: dict) -> None:
    dst = sqlite3.connect(env["dst_db"])
    dst.execute("ALTER TABLE clients DROP COLUMN created_at")
    dst.commit()
    dst.close()

    task = _make_task(env, auto_add_columns=False)
    with pytest.raises(AppError) as err:
        _run(env, task)
    assert err.value.code == "sync_mapping_invalid"


# ---------- Этап 26: автокоррекция типов колонок ----------


def _mysql_endpoint(columns: list, adapter: MagicMock) -> ResolvedEndpoint:
    """Приемник MySQL без настоящего сервера: adapter - MagicMock."""
    return ResolvedEndpoint(
        connection_id=7,
        connection_name="coordinator",
        kind="mysql",
        database="coordinator",
        table="msk_rk",
        schema=None,
        qualified="`coordinator`.`msk_rk`",
        columns=columns,
        adapter=adapter,
        read_only=False,
    )


def test_column_type_fixes_rowversion_in_mysql() -> None:
    # MSSQL rowversion (бинарный) в MySQL TIMESTAMP - колонка приемника
    # меняется на VARBINARY(8) при первичной проверке, байты проходят напрямую
    adapter = MagicMock()
    dst_column = ColumnInfo(name="upsize_ts", data_type="timestamp")
    src_column = ColumnInfo(name="upsize_ts", data_type="rowversion", max_length=8)
    mapping = SyncMapping(
        pairs=[ColumnPair(source=src_column, target=dst_column)],
        missing_target=[],
        unmapped_target=[],
        key_pairs=[],
    )
    dst = _mysql_endpoint([dst_column], adapter)

    fixes = column_type_fixes(dst, mapping)
    assert len(fixes) == 1
    fix = fixes[0]
    assert fix["column"] == "upsize_ts"
    assert fix["source_type"] == "rowversion"
    assert fix["target_type"] == "timestamp"
    assert fix["new_type"] == "VARBINARY(8)"
    assert (
        fix["sql"]
        == "ALTER TABLE `coordinator`.`msk_rk` MODIFY COLUMN `upsize_ts` VARBINARY(8) NULL"
    )

    changed = apply_column_type_fixes(dst, mapping, fixes)
    assert changed == ["upsize_ts"]
    adapter.execute.assert_called_once_with(fix["sql"])
    # метаданные карты обновлены по месту: байты rowversion теперь идут в
    # приемник напрямую, без символов-заменителей
    assert family_of(dst_column.data_type) == "binary"
    raw = bytes.fromhex("00000000036922c3")
    assert convert_value(raw, dst_column, "mysql") == raw


def test_column_type_fixes_ignore_non_binary_sources() -> None:
    # не-бинарные источники в любые приемники - конвертация значений возможна,
    # автокоррекция типов не нужна
    adapter = MagicMock()
    dst_column = ColumnInfo(name="score", data_type="BIGINT")
    mapping = SyncMapping(
        pairs=[
            ColumnPair(
                source=ColumnInfo(name="score", data_type="VARCHAR(50)"),
                target=dst_column,
            )
        ],
        missing_target=[],
        unmapped_target=[],
        key_pairs=[],
    )
    dst = _mysql_endpoint([dst_column], adapter)
    assert column_type_fixes(dst, mapping) == []
    adapter.execute.assert_not_called()


def test_column_type_fixes_skip_sqlite_receiver() -> None:
    # SQLite-приемник: аффинити типов хранит любые значения, ALTER не нужен
    adapter = MagicMock()
    dst_column = ColumnInfo(name="c", data_type="TEXT")
    mapping = SyncMapping(
        pairs=[ColumnPair(source=ColumnInfo(name="c", data_type="rowversion"), target=dst_column)],
        missing_target=[],
        unmapped_target=[],
        key_pairs=[],
    )
    dst = ResolvedEndpoint(
        connection_id=2,
        connection_name="sqlite",
        kind="sqlite",
        database=None,
        table="t",
        schema="main",
        qualified='"main"."t"',
        columns=[dst_column],
        adapter=adapter,
        read_only=False,
    )
    assert column_type_fixes(dst, mapping) == []
    adapter.execute.assert_not_called()


def test_sync_binary_source_into_text_target_stores_hex(env: dict) -> None:
    # Приемник остался текстовым (автоисправление выключено/SQLite):
    # байты вне UTF-8 хранятся hex-строкой без символов-заменителей U+FFFD
    src = sqlite3.connect(env["src_db"])
    src.execute("ALTER TABLE users ADD COLUMN payload BLOB")
    src.execute("UPDATE users SET payload = X'00000000036922C3' WHERE id = 1")
    src.commit()
    src.close()
    dst = sqlite3.connect(env["dst_db"])
    dst.execute("ALTER TABLE clients ADD COLUMN payload TEXT")
    dst.commit()
    dst.close()

    task = _make_task(env, column_map={**COLUMN_MAP, "payload": "payload"})
    stats = _run(env, task)
    assert stats["failed"] == 0
    rows = _dst_rows(env, "SELECT payload FROM clients WHERE id = 1")
    assert rows[0][0] == "00000000036922c3"
    assert "\ufffd" not in str(rows[0][0])


# ---------- P6.2 сравнение структур ----------


def test_compare_structures_report(env: dict) -> None:
    task = _make_task(env)
    report = compare_sync_task(
        get_sync_task(task.id, db_path=env["db"]), env["pool"], db_path=env["db"]
    )
    assert report["can_sync"] is True
    assert report["key_issues"] == []
    assert report["mapping"]["name"] == "title"
    assert report["missing_in_target"] == []
    # целочисленный источник против REAL приемника - различие типов
    families = {item["target_column"]: item for item in report["type_mismatches"]}
    assert families == {}


def test_compare_structures_reports_missing_and_keys(env: dict) -> None:
    dst = sqlite3.connect(env["dst_db"])
    dst.execute("ALTER TABLE clients DROP COLUMN created_at")
    dst.commit()
    dst.close()

    task = _make_task(env)
    report = compare_sync_task(
        get_sync_task(task.id, db_path=env["db"]), env["pool"], db_path=env["db"]
    )
    assert report["can_sync"] is True  # автосоздание включено
    assert [item["source_column"] for item in report["missing_in_target"]] == ["created_at"]
    assert report["columns_to_add"][0]["suggested_type"] == "TEXT"

    off = _make_task(env, name="compare-off", auto_add_columns=False)
    report_off = compare_sync_task(
        get_sync_task(off.id, db_path=env["db"]), env["pool"], db_path=env["db"]
    )
    assert report_off["can_sync"] is False

    bad_keys = _make_task(env, name="compare-keys", key_columns=["ghost"])
    report_keys = compare_sync_task(
        get_sync_task(bad_keys.id, db_path=env["db"]), env["pool"], db_path=env["db"]
    )
    assert any("ghost" in issue for issue in report_keys["key_issues"])


# ---------- P6.13 пробный прогон ----------


def test_dry_run_reports_plan_without_writes(env: dict) -> None:
    task = _make_task(env)
    stats = _run(env, task, dry_run=True)
    assert stats["dry_run"] is True
    assert stats["to_insert"] == 2
    assert stats["to_update"] == 1
    assert stats["inserted"] == 0 and stats["updated"] == 0
    # приемник не изменился
    assert (2, "Старое имя", None, None) in _dst_rows(env)
    # образцы планируемых изменений в журнале
    samples = list_sync_details(stats["run_id"], action="would_insert", db_path=env["db"])
    assert len(samples) == 2


def test_dry_run_replace_counts(env: dict) -> None:
    task = _make_task(env, mode="replace")
    stats = _run(env, task, dry_run=True)
    assert stats["to_delete"] == 2
    assert stats["to_insert"] == 3
    assert _dst_rows(env, "SELECT COUNT(*) FROM clients")[0][0] == 2


def test_dry_run_reports_would_add_columns(env: dict) -> None:
    dst = sqlite3.connect(env["dst_db"])
    dst.execute("ALTER TABLE clients DROP COLUMN created_at")
    dst.commit()
    dst.close()

    task = _make_task(env)
    stats = _run(env, task, dry_run=True)
    assert stats["would_add_columns"] == ["created_at"]
    # колонка реально не создана
    cols = _dst_rows(env, "SELECT name FROM pragma_table_info('clients')")
    assert "created_at" not in [row[0] for row in cols]


# ---------- Этап 24: создание отсутствующей таблицы приемника ----------


def _make_create_task(env: dict, **overrides) -> object:
    """Задача с таблицей приемника, которой нет в базе (users)."""
    params = {
        "name": "sync-create-target",
        "source": {"connection_id": env["src"].id, "database": None, "table": "users"},
        "target": {"connection_id": env["dst"].id, "database": None, "table": "users"},
        "mode": "upsert",
        "key_columns": ["id"],
        "column_map": {},
        "options": {"create_target_table": True},
        "db_path": env["db"],
    }
    params.update(overrides)
    return create_sync_task(**params)


def test_create_target_table_creates_missing_table(env: dict) -> None:
    task = _make_create_task(env)
    stats = _run(env, task)
    assert stats["status"] == "ok"
    assert stats["created_table"] == "users"
    assert stats["inserted"] == 3
    assert stats["updated"] == 0

    # таблица создана по структуре источника: те же колонки и первичный ключ
    rows = _dst_rows(env, "SELECT name, pk FROM pragma_table_info('users')")
    columns = {name: bool(pk) for name, pk in rows}
    assert columns["id"] is True
    assert set(columns) == {"id", "name", "active", "score", "created_at"}

    # данные перенесены
    names = [row[0] for row in _dst_rows(env, "SELECT name FROM users ORDER BY id")]
    assert names == ["Анна", "Борис", "Вера"]

    # повторный прогон - уже обычный upsert по созданной таблице
    rerun = _run(env, task)
    assert rerun["created_table"] is None
    assert rerun["inserted"] == 0 and rerun["updated"] == 3


def test_create_target_table_dry_run_does_not_create(env: dict) -> None:
    task = _make_create_task(env)
    stats = _run(env, task, dry_run=True)
    assert stats["dry_run"] is True
    assert stats["would_create_table"] is True
    assert stats["created_table"] is None
    assert stats["to_insert"] == 3
    assert stats["to_delete"] == 0
    # таблица реально не создана
    tables = _dst_rows(env, "SELECT name FROM sqlite_master WHERE type = 'table'")
    assert "users" not in [row[0] for row in tables]


def test_missing_target_table_without_option_is_404(env: dict) -> None:
    task = _make_create_task(env, options={})
    with pytest.raises(AppError) as err:
        _run(env, task)
    assert err.value.code == "table_not_found"
    # подсказка про опцию создания таблицы
    assert "Создавать таблицу приемника" in err.value.message


def test_compare_with_create_target_table(env: dict) -> None:
    task = _make_create_task(env)
    report = compare_sync_task(
        get_sync_task(task.id, db_path=env["db"]), env["pool"], db_path=env["db"]
    )
    assert report["can_sync"] is True
    assert report["target"]["would_create"] is True
    assert report["create_target_table"] is True
    assert report["key_issues"] == []
    # предложенные колонки - по числу колонок источника
    assert len(report["target"]["columns"]) == 5
    # без опции сравнение падает понятной ошибкой
    off = _make_create_task(env, name="compare-off", options={})
    with pytest.raises(AppError) as err:
        compare_sync_task(get_sync_task(off.id, db_path=env["db"]), env["pool"], db_path=env["db"])
    assert err.value.code == "table_not_found"


def test_create_target_table_option_validation(env: dict) -> None:
    with pytest.raises(AppError) as err:
        _make_create_task(env, name="bad-option", options={"create_target_table": "yes"})
    assert err.value.code == "invalid_sync_options"


# ---------- P6.9 пакеты и изоляция сбоев ----------


def test_row_error_isolated_in_keyed_mode(env: dict) -> None:
    # у приемника score NOT NULL: строка id=3 со score=NULL падает,
    # остальные строки пакета применяются, сбой уходит в журнал (P6.9, P6.10)
    dst = sqlite3.connect(env["dst_db"])
    dst.executescript("""
        DROP TABLE clients;
        CREATE TABLE clients (
            id INTEGER PRIMARY KEY,
            title TEXT,
            active INTEGER,
            score REAL NOT NULL,
            created_at TEXT
        );
        INSERT INTO clients (id, title, score) VALUES (2, 'Старое имя', 5.0);
        """)
    dst.commit()
    dst.close()

    task = _make_task(env, options={"batch_size": 10})
    stats = _run(env, task)
    assert stats["failed"] == 1
    assert stats["inserted"] == 1  # id 1
    assert stats["updated"] == 1  # id 2
    # прогон с упавшими строками - это ошибка, а не «успех»
    assert stats["status"] == "error"
    errors = list_sync_details(stats["run_id"], level="error", db_path=env["db"])
    assert len(errors) == 1
    assert errors[0]["row_key"] == "[3]"


def test_null_in_key_column_skips_row(env: dict) -> None:
    # отдельная nullable ключевая колонка: строка с NULL в ключе не синхронизируется
    src = sqlite3.connect(env["src_db"])
    src.execute("ALTER TABLE users ADD COLUMN code TEXT")
    src.execute("UPDATE users SET code = 'u' || id WHERE id IN (1, 2)")
    src.commit()
    src.close()
    dst = sqlite3.connect(env["dst_db"])
    dst.execute("ALTER TABLE clients ADD COLUMN code TEXT")
    dst.execute("DELETE FROM clients")  # приемник пуст: чистый прогон по ключу code
    dst.commit()
    dst.close()

    task = _make_task(
        env,
        key_columns=["code"],
        column_map={**COLUMN_MAP, "code": "code"},
    )
    stats = _run(env, task)
    assert stats["failed"] == 1  # id 3: NULL в ключевой колонке
    assert stats["inserted"] == 2
    assert stats["updated"] == 0
    errors = list_sync_details(stats["run_id"], level="error", db_path=env["db"])
    assert any("NULL" in (item["message"] or "") for item in errors)


def test_small_batches_cover_all_rows(env: dict) -> None:
    # 3 строки пакетами по 1: пагинация проходит все страницы (P6.9)
    task = _make_task(env, options={"batch_size": 1})
    stats = _run(env, task)
    assert stats["processed"] == 3
    assert stats["inserted"] == 2
    assert stats["updated"] == 1


# ---------- Журналы и метрики (P6.10) ----------


def test_run_recorded_in_sync_runs_with_details(env: dict) -> None:
    task = _make_task(env)
    stats = _run(env, task)
    runs = list_sync_runs(sync_task_id=task.id, db_path=env["db"])
    assert len(runs) == 1
    assert runs[0]["status"] == "ok"
    assert runs[0]["stats"]["inserted"] == stats["inserted"]

    details = list_sync_details(stats["run_id"], db_path=env["db"])
    actions = [item["action"] for item in details]
    assert actions.count("insert") == 2
    assert actions.count("update") == 1
    # operation_log фиксирует факт запуска (P6.10, единый сервис журналирования)
    from app.services.audit import list_operation_log

    operations = list_operation_log(action="sync_run", db_path=env["db"])
    assert len(operations) == 1
    assert operations[0]["rows_affected"] == stats["inserted"] + stats["updated"]


# ---------- Матрица пар: DBF -> SQLite (P6.14) ----------


def test_matrix_dbf_to_sqlite(env: dict, tmp_path: Path) -> None:
    dbf_dir = tmp_path / "dbf"
    dbf_dir.mkdir()
    tbl = dbf.Table(
        str(dbf_dir / "people.dbf"),
        "ID N(8,0); NAME C(30); AMOUNT N(10,2); ACTIVE L; DT D",
        codepage="cp1251",
    )
    tbl.open(mode=dbf.READ_WRITE)
    tbl.append((1, "Иван", 100.5, True, date(2025, 2, 1)))
    tbl.append((2, "Ольга", 250.0, False, date(2025, 2, 2)))
    tbl.close()

    dbf_conn = create_connection(
        "dbf-src",
        "dbf",
        {"folder_path": str(dbf_dir), "encoding": "cp1251"},
        db_path=env["db"],
    )
    dst = sqlite3.connect(env["dst_db"])
    dst.executescript("""
        DROP TABLE clients;
        CREATE TABLE clients (id INTEGER PRIMARY KEY, title TEXT, active INTEGER, score REAL, dt TEXT);
        """)
    dst.commit()
    dst.close()

    task = create_sync_task(
        name="dbf -> sqlite",
        source={"connection_id": dbf_conn.id, "database": None, "table": "people"},
        target={"connection_id": env["dst"].id, "database": None, "table": "clients"},
        mode="replace",
        key_columns=["ID"],
        column_map={"ID": "id", "NAME": "title", "ACTIVE": "active", "AMOUNT": "score", "DT": "dt"},
        db_path=env["db"],
    )
    stats = run_sync(get_sync_task(task.id, db_path=env["db"]), env["pool"], db_path=env["db"])
    assert stats["inserted"] == 2
    assert stats["failed"] == 0

    rows = _dst_rows(env, "SELECT id, title, active, score, dt FROM clients ORDER BY id")
    assert rows == [
        (1, "Иван", 1, 100.5, "2025-02-01"),
        (2, "Ольга", 0, 250.0, "2025-02-02"),
    ]


# ---------- Задания планировщика типа sync (P6.1 расписание) ----------


def test_sync_job_runs_engine(env: dict) -> None:
    task = _make_task(env)
    job = create_job(
        name="sync-by-schedule",
        type="sync",
        connection_id=None,
        payload={"sync_task_id": task.id},
        schedule_type="interval",
        schedule_value="3600",
        db_path=env["db"],
    )
    result = asyncio.run(run_job_once(job_id=job.id, pool_manager=env["pool"], db_path=env["db"]))
    assert result["status"] == "ok"
    assert result["stats"]["kind"] == "sync"
    assert result["stats"]["inserted"] == 2
    # движок создал свой прогон в журнале синхронизаций
    runs = list_sync_runs(sync_task_id=task.id, db_path=env["db"])
    assert len(runs) == 1
    assert runs[0]["status"] == "ok"


def test_sync_job_disabled_task_skipped(env: dict) -> None:
    task = _make_task(env)
    set_sync_task_enabled(task.id, False, db_path=env["db"])
    job = create_job(
        name="sync-disabled",
        type="sync",
        connection_id=None,
        payload={"sync_task_id": task.id},
        schedule_type="interval",
        schedule_value="3600",
        db_path=env["db"],
    )
    result = asyncio.run(run_job_once(job_id=job.id, pool_manager=env["pool"], db_path=env["db"]))
    assert result["status"] == "ok"
    assert result["stats"].get("skipped") is True
