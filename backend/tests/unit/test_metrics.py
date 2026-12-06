"""Тесты записи и чтения метрик access_metrics (P1.7)."""

from pathlib import Path

import pytest

from app.core.config import get_settings
from app.db.init_db import init_db
from app.db.service_db import service_db_session
from app.services.metrics import (
    get_metrics_summary,
    list_access_metrics,
    measure_access,
    record_access_metric,
)


def _setup_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "metrics.db"
    monkeypatch.setenv("DATABASE_PATH", str(db_path))
    get_settings.cache_clear()
    init_db()
    with service_db_session(db_path) as conn:
        conn.execute(
            "INSERT INTO connections (id, name, kind, params) VALUES (1, 'local', 'sqlite', '{}')"
        )
    return db_path


def test_record_and_measure_access_metrics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db_path = _setup_db(tmp_path, monkeypatch)
    try:
        record_access_metric(1, "ping", 12, db_path=db_path)
        with measure_access(1, "list_tables", db_path=db_path):
            pass

        items = list_access_metrics(connection_id=1, db_path=db_path)
        assert len(items) == 2
        assert items[0]["operation"] == "list_tables"
        assert items[1]["operation"] == "ping"
        assert items[1]["latency_ms"] == 12

        summary = get_metrics_summary(connection_id=1, db_path=db_path)
        assert summary["count"] == 2
        assert summary["max_latency_ms"] >= 12
    finally:
        get_settings.cache_clear()


def test_measure_access_records_even_on_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = _setup_db(tmp_path, monkeypatch)
    try:
        with pytest.raises(RuntimeError):
            with measure_access(1, "select", db_path=db_path):
                raise RuntimeError("boom")

        items = list_access_metrics(connection_id=1, db_path=db_path)
        assert len(items) == 1
        assert items[0]["operation"] == "select"
    finally:
        get_settings.cache_clear()
