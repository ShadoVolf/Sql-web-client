"""Тесты просмотра QCC (Настройки + Спецификации), вкладка «QCC — настройки и
спецификации».

Фикстура .qcc собирается Java-инструментом MdbWriter (Jackcess, Этап 25) с
таблицами Setup/Tests/Version/Data как у файлов контроля качества PK408:
проверяются разделы настроек (Основные/паразитные режимы/ДЛД), пустые
значения QCC (>= 1e30 -> прочерк), логические колонки (Да/Нет), таблица
спецификаций с русскими подписями и расшифровкой типов измерений, загрузка
файла с компьютера (data/uploads/qcc), просмотр по пути на сервере и через
подключение mdb, а также режим qcc_files обозревателя файловой системы.
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app
from app.services.native_export import create_mdb_file, mdb_writer_state
from app.services.qcc_viewer import (
    QCC_EXTENSION,
    format_value,
    is_empty_value,
    qcc_upload_dir,
    view_qcc_file,
    _section_key_for,
    _test_label,
)

MDB_WRITER_READY = mdb_writer_state()["available"]
requires_mdb_writer = pytest.mark.skipif(
    not MDB_WRITER_READY, reason="нет java/MdbWriter для сборки фикстуры .qcc"
)


# ---------------------------------------------------------------------------
# Сборка фикстуры .qcc (структура таблиц PK408, синтетические значения)
# ---------------------------------------------------------------------------

def _qcc_spec(output: str) -> dict:
    """Спецификация MdbWriter: Setup + Tests + Version + Data."""
    setup_columns = [
        {"name": "SetupID", "type": "LONG"},
        {"name": "ProgramVersion", "type": "DOUBLE"},
        {"name": "ReferenceFrequency", "type": "DOUBLE"},
        {"name": "Resistance", "type": "DOUBLE"},
        {"name": "Power", "type": "DOUBLE"},
        {"name": "PhysicalLoad", "type": "DOUBLE"},
        {"name": "ReferenceCL", "type": "DOUBLE"},
        {"name": "OriginationDate", "type": "DATE"},
        {"name": "ModificationDate", "type": "DATE"},
        {"name": "CLIsUsed", "type": "LONG"},
        {"name": "FileName", "type": "TEXT", "length": 120},
        {"name": "Description", "type": "TEXT", "length": 120},
        {"name": "Averages", "type": "LONG"},
        {"name": "SpurResistance1", "type": "DOUBLE"},
        {"name": "SpurPower1", "type": "DOUBLE"},
        {"name": "SpurSweepStart1", "type": "DOUBLE"},
        {"name": "SpurSweepStop1", "type": "DOUBLE"},
        {"name": "SpurSweepSteps1", "type": "LONG"},
        {"name": "SpurPowerUnit1", "type": "TEXT", "length": 8},
        {"name": "SpurResistance3", "type": "DOUBLE"},
        {"name": "SpurSweepExtraSettings", "type": "MEMO"},
        {"name": "DLDResistance", "type": "DOUBLE"},
        {"name": "DLDBeginPower1", "type": "DOUBLE"},
        {"name": "DLDEndPower1", "type": "DOUBLE"},
        {"name": "DLDSteps1", "type": "LONG"},
        {"name": "DLDBeginPowerUnit1", "type": "TEXT", "length": 8},
        {"name": "DLDBeginPower35", "type": "DOUBLE"},
        {"name": "DLDEndPower35", "type": "DOUBLE"},
        {"name": "DLDSteps35", "type": "LONG"},
    ]
    setup_row = [
        1,
        21.0,
        33418000.0,
        100.0,
        0.0001,
        1e30,  # пустое значение QCC
        3e-11,
        "2025-12-10 13:41:23",
        "2025-12-10 13:40:34",
        -1,  # логическая колонка: Да
        "C:\\ProgramData\\PK408\\PK408-33418.0Ka.qcc",
        "Синтетическая база теста QCC",
        1,
        10.0,
        100.0,
        1100.0,
        4352.0,
        201,
        "uW",
        1e30,  # пустое значение QCC
        None,
        20.0,
        1e-08,
        0.0005,
        10,
        "uW",
        0.0,
        0.0,
        1,
    ]

    tests_columns = [
        {"name": "TestsID", "type": "LONG"},
        {"name": "MeasurementType", "type": "TEXT", "length": 16},
        {"name": "Label", "type": "TEXT", "length": 40},
        {"name": "Unit", "type": "TEXT", "length": 16},
        {"name": "HighLimit", "type": "DOUBLE"},
        {"name": "LowLimit", "type": "DOUBLE"},
        {"name": "ReferenceValue", "type": "DOUBLE"},
        {"name": "CL1", "type": "DOUBLE"},
        {"name": "CL2", "type": "DOUBLE"},
        {"name": "FieldWidth", "type": "LONG"},
        {"name": "DecimalPlaces", "type": "LONG"},
        {"name": "ShowOnPrintout", "type": "LONG"},
        {"name": "BinMode", "type": "TEXT", "length": 16},
        {"name": "fHiDrivedBm", "type": "DOUBLE"},
        {"name": "strFilterGroupSettings", "type": "MEMO"},
    ]
    tests_rows = [
        [0, "FR", None, "ppm", 1e30, 1e30, 33433600.0, 3e-11, 1e-11, 6, 3, -1, "Off", 0.0, None],
        [1, "C1", None, "pF", 1e30, 1e30, 0.0, 1e-11, 1e-11, 6, 1, -1, "Off", 0.0, None],
        [2, "Q", None, "k", 1e30, 1e30, 0.0, 1e-11, 1e-11, 7, 1, -1, "Off", 0.0, None],
    ]

    return {
        "output": output,
        "version": "V2000",
        "tables": [
            {"name": "Setup", "columns": setup_columns, "rows": [setup_row]},
            {"name": "Tests", "columns": tests_columns, "rows": tests_rows},
            {
                "name": "Version",
                "columns": [
                    {"name": "RevID", "type": "LONG"},
                    {"name": "Version", "type": "DOUBLE"},
                ],
                "rows": [[105, 2.63]],
            },
            {
                "name": "Data",
                "columns": [
                    {"name": "DataID", "type": "LONG"},
                    {"name": "MeasurementType", "type": "TEXT", "length": 16},
                    {"name": "Value", "type": "DOUBLE"},
                    {"name": "QCStatus", "type": "TEXT", "length": 16},
                ],
                "rows": [
                    [1, "FR", 21.127, "Pass"],
                    [2, "C1", 0.0202, "Pass"],
                ],
            },
        ],
    }


@pytest.fixture(scope="module")
def qcc_file(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Собирает .qcc один раз на модуль."""
    target = tmp_path_factory.mktemp("qcc") / "PK408-33418.0Ka.qcc"
    result = create_mdb_file(_qcc_spec(str(target)))
    assert result.get("ok"), result
    return target


# ---------------------------------------------------------------------------
# Форматирование значений и разделы (чистые функции)
# ---------------------------------------------------------------------------

def test_is_empty_value():
    assert is_empty_value(None) is True
    assert is_empty_value(1e30) is True
    assert is_empty_value(-1e45) is True
    assert is_empty_value(1e29) is False
    assert is_empty_value(21.0) is False
    assert is_empty_value("текст") is False


def test_format_value():
    assert format_value(1e30) == "—"
    assert format_value(None) == "—"
    assert format_value(33418000.0) == "33418000"
    assert format_value(0.0001) == "0.0001"
    assert format_value(-1, boolean=True) == "Да"
    assert format_value(0, boolean=True) == "Нет"
    assert format_value(5, boolean=True) == "5"
    assert format_value(True) == "Да"
    assert format_value("  uW  ") == "uW"
    assert format_value("") == "—"


def test_section_key_for_families():
    assert _section_key_for("SpurResistance3") == (
        "spur-3",
        "Паразитные резонансы — режим 3",
        "Режим 3: Сопротивление, Ом",
    )
    assert _section_key_for("DLDBeginPowerUnit35")[0] == "dld-35"
    assert _section_key_for("DLDBeginPowerUnit35")[2] == "Шаг 35: Ед. изм. (мощность от)"
    assert _section_key_for("ProgramVersion")[0] == "main"
    assert _section_key_for("ProgramVersion")[2] == "Версия программы"
    assert _section_key_for("DLDResistance")[0] == "dld-common"
    assert _section_key_for("UnknownColumn")[0] == "main"
    assert _section_key_for("UnknownColumn")[2] == "UnknownColumn"


def test_test_labels():
    assert _test_label("HighLimit") == "Верхний предел"
    assert _test_label("fHiDrivedBm") == "Высокое возбуждение, дБм"
    assert _test_label("NoSuchColumn") == "NoSuchColumn"


# ---------------------------------------------------------------------------
# Просмотр файла: сервис (требует фикстуру .qcc)
# ---------------------------------------------------------------------------

@requires_mdb_writer
def test_view_qcc_file(qcc_file: Path):
    view = view_qcc_file(qcc_file)

    # Файл и формат
    assert view["file"]["name"] == "PK408-33418.0Ka.qcc"
    assert view["file"]["size_bytes"] > 0
    assert view["format"]["revision"] == 2.63
    assert view["format"]["rev_id"] == 105

    # Сводка таблиц
    names = {table["name"]: table for table in view["tables"]}
    assert names["Setup"]["rows"] == 1
    assert names["Tests"]["rows"] == 3
    assert names["Data"]["rows"] == 2

    # Настройки: развернуты в «Параметр | Значение», разделы по порядку
    settings = view["settings"]
    assert settings["table"] == "Setup"
    assert settings["rows_in_file"] == 1
    assert settings["total"] == 29  # число колонок Setup в фикстуре
    keys = [section["key"] for section in settings["sections"]]
    assert keys[0] == "main"
    assert "spur-1" in keys and "spur-3" in keys
    assert "dld-common" in keys
    assert keys[-1] == "dld-35"
    assert keys.index("main") < keys.index("spur-1") < keys.index("dld-common")

    by_parameter = {
        item["parameter"]: item
        for section in settings["sections"]
        for item in section["items"]
    }
    # Значения: числа без «.0», пустые QCC прочерком, логическое Да/Нет
    assert by_parameter["ProgramVersion"]["display"] == "21"
    assert by_parameter["ReferenceFrequency"]["display"] == "33418000"
    assert by_parameter["PhysicalLoad"]["display"] == "—"
    assert by_parameter["SpurResistance3"]["display"] == "—"
    assert by_parameter["CLIsUsed"]["display"] == "Да"
    assert by_parameter["SpurPowerUnit1"]["display"] == "uW"
    assert by_parameter["Description"]["display"] == "Синтетическая база теста QCC"
    assert by_parameter["DLDBeginPower1"]["display"] == "1e-08"

    # Спецификации: строка = тип измерения, подписи колонок русские
    specs = view["specifications"]
    assert specs["table"] == "Tests"
    assert len(specs["rows"]) == 3
    labels = {column["name"]: column["label"] for column in specs["columns"]}
    assert labels["HighLimit"] == "Верхний предел"
    assert labels["ShowOnPrintout"] == "Показывать в отчёте"
    assert specs["rows"][0]["MeasurementType"] == "FR"
    assert specs["rows"][0]["HighLimit"] == 1e30
    assert specs["measurement_type_labels"]["FR"] == "Частота резонанса"
    assert specs["measurement_type_labels"]["Q"] == "Добротность"


@requires_mdb_writer
def test_view_qcc_file_wrong_extension(tmp_path: Path):
    from app.core.errors import AppError

    other = tmp_path / "sample.mdb"
    other.write_bytes(b"stub")
    with pytest.raises(AppError) as exc_info:
        view_qcc_file(other)
    assert exc_info.value.code == "qcc_invalid_extension"


@requires_mdb_writer
def test_view_qcc_file_not_found(tmp_path: Path):
    from app.core.errors import AppError

    with pytest.raises(AppError) as exc_info:
        view_qcc_file(tmp_path / "missing.qcc")
    assert exc_info.value.code == "qcc_file_not_found"


# ---------------------------------------------------------------------------
# REST API: список, просмотр по пути, загрузка, подключение
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> TestClient:
    service_db = tmp_path / "service.db"
    monkeypatch.setenv("DATABASE_PATH", str(service_db))
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as test_client:
        yield test_client
    get_settings.cache_clear()


@requires_mdb_writer
def test_api_qcc_list(client: TestClient, qcc_file: Path):
    response = client.get("/api/qcc-viewer/list")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["limits"]["allowed_extensions"] == [QCC_EXTENSION]
    assert data["limits"]["max_upload_mb"] > 0
    # Пока ничего не загружено - список пуст
    assert data["files"] == []


@requires_mdb_writer
def test_api_qcc_view_by_path(client: TestClient, qcc_file: Path):
    response = client.get("/api/qcc-viewer/view", params={"path": str(qcc_file)})
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["file"]["name"] == "PK408-33418.0Ka.qcc"
    assert data["settings"]["total"] == 29
    assert len(data["specifications"]["rows"]) == 3

    # Просмотр записывается в журнал операций
    logs = client.get("/api/logs/operations").json()
    actions = [entry["action"] for entry in logs.get("items", [])]
    assert "qcc_viewer_view" in actions


@requires_mdb_writer
def test_api_qcc_view_bad_path(client: TestClient, qcc_file: Path):
    # Не .qcc
    response = client.get("/api/qcc-viewer/view", params={"path": __file__})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "qcc_invalid_extension"

    # Несуществующий файл
    response = client.get(
        "/api/qcc-viewer/view", params={"path": "/nonexistent/file.qcc"}
    )
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "qcc_file_not_found"


@requires_mdb_writer
def test_api_qcc_upload_and_view(client: TestClient, qcc_file: Path):
    payload = qcc_file.read_bytes()
    response = client.post(
        "/api/qcc-viewer/upload",
        files={"file": ("PK408-upload.qcc", io.BytesIO(payload), "application/octet-stream")},
    )
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["file"]["name"] == "PK408-upload.qcc"
    assert data["settings"]["table"] == "Setup"

    # Файл появился в каталоге загрузок и в списке
    stored = Path(data["file"]["path"])
    assert stored.exists()
    assert stored.parent == qcc_upload_dir()
    listing = client.get("/api/qcc-viewer/list").json()
    assert any(item["name"].startswith("PK408-upload") for item in listing["files"])

    # Загруженный файл открывается повторно по пути (имя - как на сервере)
    again = client.get("/api/qcc-viewer/view", params={"path": str(stored)})
    assert again.status_code == 200
    assert again.json()["file"]["name"] == stored.name


@requires_mdb_writer
def test_api_qcc_upload_wrong_extension(client: TestClient):
    response = client.post(
        "/api/qcc-viewer/upload",
        files={"file": ("notes.txt", io.BytesIO(b"not a qcc"), "text/plain")},
    )
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "qcc_invalid_extension"


@requires_mdb_writer
def test_api_qcc_view_connection(client: TestClient, qcc_file: Path):
    created = client.post(
        "/api/connections",
        json={
            "name": "qcc-conn",
            "kind": "mdb",
            "params": {"file_path": str(qcc_file)},
        },
    )
    assert created.status_code == 201, created.text
    connection_id = created.json()["id"]

    response = client.get(f"/api/qcc-viewer/view-connection/{connection_id}")
    assert response.status_code == 200, response.text
    data = response.json()
    assert data["file"]["source"] == "connection"
    assert data["file"]["name"] == "PK408-33418.0Ka.qcc"
    assert data["settings"]["total"] == 29


@requires_mdb_writer
def test_api_browse_qcc_files_mode(client: TestClient, qcc_file: Path):
    response = client.get(
        "/api/files/browse", params={"path": str(qcc_file.parent), "mode": "qcc_files"}
    )
    assert response.status_code == 200, response.text
    data = response.json()
    suffixes = {entry["suffix"] for entry in data["entries"] if not entry["is_dir"]}
    assert suffixes == {".qcc"}
    assert any(entry["name"] == "PK408-33418.0Ka.qcc" for entry in data["entries"])
