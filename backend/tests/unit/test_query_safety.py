"""Тесты защиты при выполнении SQL: лимиты строк, таймаут и проверка WHERE (P3.11)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def _prepare_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(
            """
            CREATE TABLE records (id INTEGER PRIMARY KEY, label TEXT NOT NULL, active INTEGER NOT NULL);
            INSERT INTO records (id, label, active) VALUES
              (1, 'alpha', 1),
              (2, 'beta', 1),
              (3, 'gamma', 0);
            """
        )
        conn.commit()
    finally:
        conn.close()


def test_query_limits_and_timeout_enforcement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    _prepare_db(target_db)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("QUERY_DEFAULT_LIMIT", "2")
    monkeypatch.setenv("QUERY_MAX_ROWS", "5")
    monkeypatch.setenv("QUERY_DEFAULT_TIMEOUT_MS", "2000")
    monkeypatch.setenv("QUERY_MAX_TIMEOUT_MS", "3000")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            limits = client.get("/api/queries/limits")
            assert limits.status_code == 200
            assert limits.json() == {
                "default_limit": 2,
                "max_rows": 5,
                "default_timeout_ms": 2000,
                "max_timeout_ms": 3000,
            }

            conn_id = client.post(
                "/api/connections",
                json={
                    "name": "safety-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            ).json()["id"]

            # При отсутствии limit используется query_default_limit=2
            r_def = client.post(
                f"/api/connections/{conn_id}/query",
                json={"sql": "SELECT id, label FROM records ORDER BY id"},
            )
            assert r_def.status_code == 200
            assert r_def.json()["row_count"] == 2
            assert r_def.json()["truncated"] is True

            # Превышение query_max_rows отклоняется (400)
            r_rows = client.post(
                f"/api/connections/{conn_id}/query",
                json={"sql": "SELECT id FROM records", "limit": 6},
            )
            assert r_rows.status_code == 400
            assert r_rows.json()["error"]["code"] == "max_rows_exceeded"

            # Превышение query_max_timeout_ms отклоняется на /query, /script и /explain
            r_to_q = client.post(
                f"/api/connections/{conn_id}/query",
                json={"sql": "SELECT id FROM records", "timeout_ms": 3500},
            )
            assert r_to_q.status_code == 400
            assert r_to_q.json()["error"]["code"] == "max_timeout_exceeded"

            r_to_s = client.post(
                f"/api/connections/{conn_id}/script",
                json={"sql": "SELECT 1; SELECT 2;", "timeout_ms": 4000},
            )
            assert r_to_s.status_code == 400
            assert r_to_s.json()["error"]["code"] == "max_timeout_exceeded"

            r_to_e = client.post(
                f"/api/connections/{conn_id}/explain",
                json={"sql": "SELECT id FROM records", "timeout_ms": 4000},
            )
            assert r_to_e.status_code == 400
            assert r_to_e.json()["error"]["code"] == "max_timeout_exceeded"

            # Реальный таймаут выполнения долгого запроса возвращает 408 query_timeout
            r_slow = client.post(
                f"/api/connections/{conn_id}/query",
                json={
                    "timeout_ms": 120,
                    "sql": (
                        "WITH RECURSIVE cnt(x) AS ("
                        "SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 50000000"
                        ") SELECT COUNT(*) FROM cnt"
                    ),
                },
            )
            assert r_slow.status_code == 408
            assert r_slow.json()["error"]["code"] == "query_timeout"
    finally:
        get_settings.cache_clear()


def test_update_and_delete_without_where_require_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    _prepare_db(target_db)

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={
                    "name": "where-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            ).json()["id"]

            # UPDATE с WHERE выполняется сразу без предупреждения
            r_safe = client.post(
                f"/api/connections/{conn_id}/query",
                json={"sql": "UPDATE records SET label = 'alpha-1' WHERE id = 1"},
            )
            assert r_safe.status_code == 200
            assert r_safe.json()["row_count"] == 1
            assert r_safe.json()["warning"] is None

            # UPDATE/DELETE без WHERE (включая 'WHERE' в строке, комментарии и CTE) блокируются
            risky_queries = [
                "UPDATE records SET active = 0",
                "UPDATE records SET label = 'WHERE id = 1' -- WHERE id = 1",
                "DELETE FROM records",
                "WITH dead AS (SELECT id FROM records WHERE active = 0) DELETE FROM records",
            ]
            for sql in risky_queries:
                blocked = client.post(
                    f"/api/connections/{conn_id}/query",
                    json={"sql": sql},
                )
                assert blocked.status_code == 400
                err = blocked.json()["error"]
                assert err["code"] == "missing_where_confirmation"
                assert err["details"]["requires_confirmation"] is True

            # Все 3 строки в БД по-прежнему целы
            check = client.post(
                f"/api/connections/{conn_id}/query",
                json={"sql": "SELECT COUNT(*) FROM records"},
            )
            assert check.json()["rows"] == [[3]]

            # После confirm_no_where=True запрос выполняется и возвращает warning
            confirmed = client.post(
                f"/api/connections/{conn_id}/query",
                json={"sql": "UPDATE records SET active = 0", "confirm_no_where": True},
            )
            assert confirmed.status_code == 200
            assert confirmed.json()["row_count"] == 3
            assert confirmed.json()["warning"] is not None

            # Сценарий с DELETE без WHERE также требует подтверждения
            script_blocked = client.post(
                f"/api/connections/{conn_id}/script",
                json={"sql": "SELECT COUNT(*) FROM records; DELETE FROM records;"},
            )
            assert script_blocked.status_code == 400
            assert script_blocked.json()["error"]["code"] == "missing_where_confirmation"
            assert (
                script_blocked.json()["error"]["details"]["statements"][0]["statement_index"] == 2
            )

            script_ok = client.post(
                f"/api/connections/{conn_id}/script",
                json={
                    "sql": "SELECT COUNT(*) FROM records; DELETE FROM records;",
                    "confirm_no_where": True,
                },
            )
            assert script_ok.status_code == 200
            assert script_ok.json()["warning"] is not None
            assert script_ok.json()["results"][1]["row_count"] == 3
    finally:
        get_settings.cache_clear()
