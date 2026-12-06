"""Тесты отмены выполняющегося SQL-запроса (P3.2)."""

import sqlite3
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app


def test_cancel_running_query_and_missing_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_db = tmp_path / "service.db"
    target_db = tmp_path / "target.db"
    conn = sqlite3.connect(target_db)
    conn.close()

    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            conn_id = client.post(
                "/api/connections",
                json={
                    "name": "cancel-sqlite",
                    "kind": "sqlite",
                    "params": {"file_path": str(target_db)},
                },
            ).json()["id"]

            # Несуществующий query_id
            miss = client.post("/api/queries/missing-id/cancel")
            assert miss.status_code == 200
            assert miss.json() == {"query_id": "missing-id", "cancelled": False}

            result_holder: dict[str, object] = {}

            def _run_slow() -> None:
                resp = client.post(
                    f"/api/connections/{conn_id}/query",
                    json={
                        "query_id": "slow-qid",
                        "timeout_ms": 15000,
                        "sql": (
                            "WITH RECURSIVE cnt(x) AS ("
                            "SELECT 1 UNION ALL SELECT x + 1 FROM cnt WHERE x < 20000000"
                            ") SELECT COUNT(*) FROM cnt"
                        ),
                    },
                )
                result_holder["status_code"] = resp.status_code
                result_holder["body"] = resp.json()

            thread = threading.Thread(target=_run_slow, daemon=True)
            thread.start()

            cancelled_ok = False
            for _ in range(40):
                active = client.get("/api/queries/active").json()
                if any(item["query_id"] == "slow-qid" for item in active):
                    cancel_resp = client.post("/api/queries/slow-qid/cancel")
                    assert cancel_resp.status_code == 200
                    cancelled_ok = cancel_resp.json()["cancelled"]
                    break
                time.sleep(0.025)

            thread.join(timeout=5)
            assert cancelled_ok is True
            assert result_holder["status_code"] == 200
            assert result_holder["body"]["status"] == "cancelled"  # type: ignore[index]
    finally:
        get_settings.cache_clear()
