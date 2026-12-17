"""Тесты универсальной конвертации форматов файлов (Этап 28).

Проверяется сервис services/file_convert.py и API /api/file-convert:

- определение входного формата по расширению и отклонение неизвестных;
- конвертация CSV во все выходные форматы (xlsx/dbf/mdt/sqlite/json/csv)
  с сохранением строк и типов;
- чтение DBF/MDT в обеих кодировках (cp866/cp1251) с кириллицей;
- многостраничные источники: SQLite (таблицы), XLSX (листы), JSON
  (формат конвертера и список записей) переносятся целиком;
- API: каталог форматов (GET /api/file-convert/formats) и конвертация
  загруженного файла (POST /api/file-convert, multipart).
"""

import csv
import io
import json
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.file_convert import (
    DBF_ENCODINGS,
    ConvertTable,
    convert_file,
    detect_input_format,
    formats_report,
    read_tables_from_file,
)

CSV_CONTENT = (
    "Position,Temp,Fs,R,Name\n"
    "A1,25.0,1000000,12.5,Кварц-1\n"
    "A2,85.0,1000500,13.0,Кварц-2\n"
    "A3,25.0,1000100,12.6,Кварц-3\n"
)


def _write_csv(path: Path, content: str = CSV_CONTENT) -> Path:
    path.write_text(content, encoding="utf-8-sig")
    return path


def _write_dbf(path: Path, encoding: str = "cp1251") -> Path:
    import dbf

    table = dbf.Table(
        str(path),
        "NAME C(20); TEMP N(10,2); FS N(18,4)",
        codepage=encoding,
    )
    table.open(mode=dbf.READ_WRITE)
    try:
        table.append({"NAME": "Кварц А1", "TEMP": 25.5, "FS": 1000000.0})
        table.append({"NAME": "Кварц А2", "TEMP": 85.0, "FS": 1000500.0})
    finally:
        table.close()
    return path


def _write_sqlite(path: Path) -> Path:
    conn = sqlite3.connect(path)
    try:
        conn.execute("CREATE TABLE Measurement (Position TEXT, Temp REAL, Fs REAL)")
        conn.executemany(
            "INSERT INTO Measurement VALUES (?,?,?)",
            [("A1", 25.0, 1000000.0), ("A2", 85.0, 1000500.0)],
        )
        conn.execute("CREATE TABLE Batch (BatchID INTEGER, Name TEXT)")
        conn.executemany(
            "INSERT INTO Batch VALUES (?,?)",
            [(1, "Партия-1"), (2, "Партия-2")],
        )
        conn.commit()
    finally:
        conn.close()
    return path


# ------------------------------------------------------------ Определение формата


def test_detect_input_format_known() -> None:
    assert detect_input_format("kh7700.dbf") == "dbf"
    assert detect_input_format("run1.mdt") == "mdt"
    assert detect_input_format("W300.mdb") == "mdb"
    assert detect_input_format("MSK_204.db") == "sqlite"
    assert detect_input_format("MSK_204.sqlite") == "sqlite"
    assert detect_input_format("data.csv") == "csv"
    assert detect_input_format("report.xlsx") == "xlsx"
    assert detect_input_format("export.json") == "json"


def test_detect_input_format_unknown_extension() -> None:
    from app.core.errors import AppError

    with pytest.raises(AppError) as exc:
        detect_input_format("protocol.pdf")
    assert exc.value.code == "convert_unsupported_input"
    assert exc.value.http_status == 400


def test_formats_report_lists_all_outputs() -> None:
    report = formats_report()
    outputs = {item["key"] for item in report["output_formats"]}
    assert outputs == {"csv", "xlsx", "json", "sqlite", "mdb", "dbf", "mdt"}
    inputs = {item["key"] for item in report["input_formats"]}
    assert {"dbf", "mdt", "mdb", "sqlite", "csv", "xlsx", "json"} <= inputs
    assert set(DBF_ENCODINGS) == {"cp866", "cp1251"}


# ------------------------------------------------------------ CSV -> все форматы


def test_convert_csv_to_xlsx() -> None:
    import tempfile

    from openpyxl import load_workbook

    tmp = Path(tempfile.mkdtemp())
    src = _write_csv(tmp / "measure.csv")
    result = convert_file(src, "measure.csv", target_format="xlsx")
    assert result.filename == "measure.xlsx"
    assert result.tables == ["measure"]
    assert result.row_count == 3
    wb = load_workbook(io.BytesIO(result.content))
    ws = wb.active
    header = [cell.value for cell in ws[1]]
    assert header == ["Position", "Temp", "Fs", "R", "Name"]
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    assert rows[0][0] == "A1"
    assert float(rows[0][1]) == 25.0
    assert rows[0][4] == "Кварц-1"


def test_convert_csv_to_dbf_preserves_values() -> None:
    import shutil
    import tempfile

    import dbf

    tmp = Path(tempfile.mkdtemp())
    src = _write_csv(tmp / "measure.csv")
    result = convert_file(src, "measure.csv", target_format="dbf")
    assert result.filename == "measure.dbf"
    work = Path(tempfile.mkdtemp())
    path = work / "measure.dbf"
    try:
        path.write_bytes(result.content)
        tbl = dbf.Table(str(path), codepage="cp1251")
        tbl.open(mode=dbf.READ_ONLY)
        try:
            assert [str(name) for name in tbl.field_names] == [
                "POSITION",
                "TEMP",
                "FS",
                "R",
                "NAME",
            ]
            records = list(tbl)
            assert len(records) == 3
            # C(n) поля DBF фиксированной длины - при чтении дополняются пробелами
            assert records[0].POSITION.rstrip() == "A1"
            assert float(records[0].TEMP) == 25.0
            assert float(records[1].FS) == 1000500.0
            assert str(records[0].NAME).rstrip() == "Кварц-1"
        finally:
            tbl.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_convert_csv_to_mdt() -> None:
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    src = _write_csv(tmp / "measure.csv")
    result = convert_file(src, "measure.csv", target_format="mdt")
    assert result.filename == "measure.mdt"
    tables = read_tables_from_file_from_bytes(result.content, "measure.mdt")
    assert tables[0].row_count == 3
    assert tables[0].rows[0][0] == "A1"


def read_tables_from_file_from_bytes(content: bytes, filename: str, **kwargs) -> list[ConvertTable]:
    """Читает таблицы из байтов результата (временный файл + read_tables_from_file)."""
    import tempfile

    work = Path(tempfile.mkdtemp())
    path = work / filename
    try:
        path.write_bytes(content)
        return read_tables_from_file(path, filename, **kwargs)
    finally:
        import shutil

        shutil.rmtree(work, ignore_errors=True)


def test_convert_csv_to_sqlite() -> None:
    import shutil
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    src = _write_csv(tmp / "measure.csv")
    result = convert_file(src, "measure.csv", target_format="sqlite")
    assert result.filename == "measure.db"
    work = Path(tempfile.mkdtemp())
    path = work / "measure.db"
    try:
        path.write_bytes(result.content)
        conn = sqlite3.connect(path)
        try:
            rows = conn.execute('SELECT * FROM "measure"').fetchall()
            assert len(rows) == 3
            assert rows[0][0] == "A1"
            assert rows[1][2] == 1000500.0
        finally:
            conn.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_convert_csv_to_json_converter_format() -> None:
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    src = _write_csv(tmp / "measure.csv")
    result = convert_file(src, "measure.csv", target_format="json")
    assert result.filename == "measure.json"
    payload = json.loads(result.content)
    assert payload["table_count"] == 1
    table = payload["tables"][0]
    assert table["name"] == "measure"
    assert table["columns"] == ["Position", "Temp", "Fs", "R", "Name"]
    assert table["rows"][0] == ["A1", 25.0, 1000000, 12.5, "Кварц-1"]


def test_convert_csv_roundtrip_csv() -> None:
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    src = _write_csv(tmp / "measure.csv")
    result = convert_file(src, "measure.csv", target_format="csv")
    text = result.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["Position", "Temp", "Fs", "R", "Name"]
    assert rows[1][0] == "A1"
    assert rows[2][2] == "1000500"


def test_convert_unknown_target_format() -> None:
    import tempfile

    from app.core.errors import AppError

    tmp = Path(tempfile.mkdtemp())
    src = _write_csv(tmp / "measure.csv")
    with pytest.raises(AppError) as exc:
        convert_file(src, "measure.csv", target_format="pdf")
    assert exc.value.code == "convert_unsupported_output"


# ------------------------------------------------------------ DBF/MDT источники


@pytest.mark.parametrize("encoding", ["cp866", "cp1251"])
def test_convert_dbf_to_xlsx_and_json(encoding: str) -> None:
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    src = _write_dbf(tmp / "kh7700.dbf", encoding=encoding)
    result = convert_file(src, "kh7700.dbf", target_format="xlsx", encoding=encoding)
    assert result.row_count == 2
    payload = json.loads(
        convert_file(src, "kh7700.dbf", target_format="json", encoding=encoding).content
    )
    table = payload["tables"][0]
    assert table["columns"] == ["NAME", "TEMP", "FS"]
    assert table["rows"][0] == ["Кварц А1", 25.5, 1000000.0]


def test_convert_mdt_to_csv_cyrillic() -> None:
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    src = _write_dbf(tmp / "run1.mdt", encoding="cp1251")
    result = convert_file(src, "run1.mdt", target_format="csv", encoding="cp1251")
    assert result.filename == "run1.csv"
    text = result.content.decode("utf-8-sig")
    rows = list(csv.reader(io.StringIO(text)))
    assert rows[0] == ["NAME", "TEMP", "FS"]
    assert rows[1][0] == "Кварц А1"


def test_convert_dbf_bad_encoding_rejected() -> None:
    import tempfile

    from app.core.errors import AppError

    tmp = Path(tempfile.mkdtemp())
    src = _write_dbf(tmp / "kh7700.dbf")
    with pytest.raises(AppError) as exc:
        convert_file(src, "kh7700.dbf", target_format="csv", encoding="koi8-r")
    assert exc.value.code == "convert_bad_encoding"


# ------------------------------------------------- Многостраничные источники


def test_convert_sqlite_multitable_to_xlsx_sheets() -> None:
    import tempfile

    from openpyxl import load_workbook

    tmp = Path(tempfile.mkdtemp())
    src = _write_sqlite(tmp / "tch.db")
    result = convert_file(src, "tch.db", target_format="xlsx")
    assert result.tables == ["Batch", "Measurement"]
    wb = load_workbook(io.BytesIO(result.content))
    assert set(wb.sheetnames) == {"Batch", "Measurement"}
    ws = wb["Measurement"]
    header = [cell.value for cell in ws[1]]
    assert header == ["Position", "Temp", "Fs"]
    rows = list(ws.iter_rows(min_row=2, values_only=True))
    assert len(rows) == 2


def test_convert_sqlite_to_mdb_and_back() -> None:
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    src = _write_sqlite(tmp / "tch.db")
    result = convert_file(src, "tch.db", target_format="mdb")
    assert result.filename == "tch.mdb"
    tables = read_tables_from_file_from_bytes(result.content, "tch.mdb")
    by_name = {table.name: table for table in tables}
    assert set(by_name) == {"Batch", "Measurement"}
    # access-parser возвращает колонки в своем порядке - сопоставляем по именам
    measurement = by_name["Measurement"]
    positions = dict(zip(measurement.columns, range(len(measurement.columns)), strict=False))
    row = measurement.rows[0]
    assert row[positions["Position"]] == "A1"
    assert float(row[positions["Temp"]]) == 25.0


def test_convert_json_converter_format_to_sqlite() -> None:
    import shutil
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    payload = {
        "tables": [
            {"name": "Item", "columns": ["ID", "Serial"], "rows": [[1, "SN-001"]]},
            {
                "name": "Measurement",
                "columns": ["Position", "Temp"],
                "rows": [["A1", 25.0], ["A2", 85.0]],
            },
        ]
    }
    src = tmp / "multi.json"
    src.write_bytes(json.dumps(payload, ensure_ascii=False).encode("utf-8"))
    result = convert_file(src, "multi.json", target_format="sqlite")
    assert result.tables == ["Item", "Measurement"]
    assert result.row_count == 3
    work = Path(tempfile.mkdtemp())
    path = work / "multi.db"
    try:
        path.write_bytes(result.content)
        conn = sqlite3.connect(path)
        try:
            assert conn.execute("SELECT COUNT(*) FROM Item").fetchone()[0] == 1
            assert conn.execute("SELECT COUNT(*) FROM Measurement").fetchone()[0] == 2
        finally:
            conn.close()
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_convert_json_records_list_to_xlsx() -> None:
    import tempfile

    tmp = Path(tempfile.mkdtemp())
    records = [
        {"Position": "A1", "Temp": 25.0},
        {"Position": "A2", "Temp": 85.0},
    ]
    src = tmp / "records.json"
    src.write_bytes(json.dumps(records, ensure_ascii=False).encode("utf-8"))
    result = convert_file(src, "records.json", target_format="xlsx")
    assert result.tables == ["records"]
    tables = read_tables_from_file_from_bytes(result.content, "records.xlsx")
    assert tables[0].columns == ["Position", "Temp"]
    assert tables[0].rows[0][1] == 25.0


def test_convert_xlsx_multisheet_to_dbf_uses_first_table() -> None:
    import tempfile

    from openpyxl import Workbook

    tmp = Path(tempfile.mkdtemp())
    wb = Workbook()
    ws1 = wb.active
    ws1.title = "Measurement"
    ws1.append(["Position", "Temp"])
    ws1.append(["A1", 25.0])
    ws2 = wb.create_sheet("Info")
    ws2.append(["Note"])
    ws2.append(["второй лист"])
    src = tmp / "book.xlsx"
    wb.save(src)
    result = convert_file(src, "book.xlsx", target_format="dbf")
    assert result.tables == ["Measurement", "Info"]
    tables = read_tables_from_file_from_bytes(result.content, "book.dbf")
    assert tables[0].columns == ["POSITION", "TEMP"]
    assert tables[0].row_count == 1


# ------------------------------------------------------------ API


@pytest.fixture()
def convert_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        yield {"client": client}
    get_settings.cache_clear()


def test_api_convert_formats(convert_env: dict) -> None:
    client = convert_env["client"]
    resp = client.get("/api/file-convert/formats")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert {item["key"] for item in data["output_formats"]} >= {
        "csv",
        "xlsx",
        "json",
        "sqlite",
        "dbf",
        "mdt",
    }
    assert "mdb_writer_available" in data


def test_api_convert_csv_to_xlsx(convert_env: dict) -> None:
    client = convert_env["client"]
    resp = client.post(
        "/api/file-convert",
        files={"file": ("measure.csv", CSV_CONTENT.encode("utf-8-sig"), "text/csv")},
        data={"target_format": "xlsx", "encoding": "cp866"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert "filename*=UTF-8''measure.xlsx" in resp.headers["content-disposition"]


def test_api_convert_dbf_to_json_cyrillic(convert_env: dict) -> None:
    import tempfile

    client = convert_env["client"]
    work = Path(tempfile.mkdtemp())
    dbf_path = _write_dbf(work / "kh7700.dbf", encoding="cp1251")
    try:
        resp = client.post(
            "/api/file-convert",
            files={"file": ("kh7700.dbf", dbf_path.read_bytes(), "application/x-dbf")},
            data={"target_format": "json", "encoding": "cp1251"},
        )
        assert resp.status_code == 200, resp.text
        payload = json.loads(resp.content)
        assert payload["tables"][0]["rows"][0][0] == "Кварц А1"
    finally:
        import shutil

        shutil.rmtree(work, ignore_errors=True)


def test_api_convert_unknown_target_format_400(convert_env: dict) -> None:
    client = convert_env["client"]
    resp = client.post(
        "/api/file-convert",
        files={"file": ("measure.csv", CSV_CONTENT.encode("utf-8-sig"), "text/csv")},
        data={"target_format": "pdf"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "convert_unsupported_output"


def test_api_convert_unsupported_input_400(convert_env: dict) -> None:
    client = convert_env["client"]
    resp = client.post(
        "/api/file-convert",
        files={"file": ("protocol.pdf", b"%PDF-1.4", "application/pdf")},
        data={"target_format": "xlsx"},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "convert_unsupported_input"
