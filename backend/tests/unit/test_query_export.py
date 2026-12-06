"""Тесты экспорта результата SQL-запроса в CSV и XLSX (P3.10)."""

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.core.config import get_settings
from app.main import create_app
from app.services.audit import list_operation_log


def test_export_query_result_csv_and_xlsx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    service_db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()

    try:
        app = create_app()
        with TestClient(app) as client:
            payload = {
                "columns": ["id", "title", "amount"],
                "rows": [[1, "Отчет за день", 42.5], [2, None, 10]],
                "filename": "report_1",
            }

            r_csv = client.post(
                "/api/queries/export",
                headers={"X-User": "alice"},
                json={"format": "csv", **payload},
            )
            assert r_csv.status_code == 200
            assert r_csv.headers["content-type"].startswith("text/csv")
            assert 'filename="report_1.csv"' in r_csv.headers["content-disposition"]
            text = r_csv.content.decode("utf-8-sig")
            lines = text.strip().splitlines()
            assert lines == ["id,title,amount", "1,Отчет за день,42.5", "2,,10"]

            r_xlsx = client.post(
                "/api/queries/export",
                headers={"X-User": "alice"},
                json={"format": "xlsx", **payload},
            )
            assert r_xlsx.status_code == 200
            assert "spreadsheetml" in r_xlsx.headers["content-type"]
            assert 'filename="report_1.xlsx"' in r_xlsx.headers["content-disposition"]

            wb = load_workbook(io.BytesIO(r_xlsx.content))
            ws = wb.active
            assert ws is not None
            assert [cell.value for cell in ws[1]] == ["id", "title", "amount"]
            assert [cell.value for cell in ws[2]] == [1, "Отчет за день", 42.5]
            assert [cell.value for cell in ws[3]] == [2, None, 10]

            ops = list_operation_log(db_path=service_db)
            assert [o["action"] for o in ops] == ["query_export_xlsx", "query_export_csv"]
    finally:
        get_settings.cache_clear()
