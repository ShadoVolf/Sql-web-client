"""Тесты просмотра файлов-источников MDB/MDT/DBF (Этап 21).

Фикстуры создают реальные файлы измерений: DBF KH7700 (XTALROW/TEMP/FS/
RS/C0/C1/Q/L + DLD_RS1/DLD_FS1 - спуры нежелательных резонансов), MDT
TTS100 (RINGPOS/SETPOINT/F0_MHZ/Q_K/R_OHMS/C0_PF/C1_FF/L1_MH) и MDB
Saunders W2200 - фикстура access_sample.mdb (таблицы Crystal Data,
Post Process Data). Проверяется определение типа по расширению, таблицы
файла, разбор основных параметров (Позиции | Temp | Freq | R | Q | C0 |
C1 | L | Rsp1 | Frsp1) и границы: пустая таблица, Saunders DEF-значения
1e+30, ошибки выбора таблицы и неподдерживаемого типа подключения.
"""

from __future__ import annotations

from pathlib import Path

import dbf
import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app

# Реальный Saunders-файл измерений W2200 (Access 2000, Crystal Data),
# приложенный к задаче; фикстура access_sample.mdb - Jet4-тестовая база
# без таблиц Saunders, для W2200 не подходит
W2200_REAL = Path("/home/z/my-project/upload/260815-1ch1.mdb")


# ---------------------------------------------------------------------------
# Фикстуры файлов измерений
# ---------------------------------------------------------------------------


def _make_kh7700_dbf(path: Path) -> None:
    """DBF-файл KH7700: XTALROW/TEMP/FS/FL/RS/C0/C1/Q/L + спуры DLD_RS1 + SSCAN."""
    table = dbf.Table(
        str(path),
        "XTALROW C(12); TEMP N(6,2); STATUS C(16); FS N(19,10); "
        "FL N(19,10); RS N(14,6); C0 N(12,6); C1 N(11,6); "
        "Q N(14,6); L N(14,6); DLD_RS1 N(12,2); DLD_FS1 N(19,10); "
        "SSCAN_FS1 N(19,10); SSCAN_RS1 N(12,2)",
        codepage="cp866",
    )
    table.open(mode=dbf.READ_WRITE)
    try:
        table.append(
            (
                "A1",
                -40.0,
                "Stable",
                59992991.4,
                0.0,
                52.31,
                3.53,
                0.237,
                213.69,
                29.65,
                104.62,
                60100000.0,
                60400000.0,
                200.0,
            )
        )
        table.append(
            (
                "A2",
                -40.0,
                "Stable",
                59993021.8,
                59988021.0,
                57.28,
                3.53,
                0.236,
                195.83,
                29.76,
                114.56,
                60200000.0,
                0.0,
                0.0,
            )
        )
        table.append(
            (
                "A1",
                25.0,
                "Stable",
                60000000.0,
                0.0,
                55.0,
                3.5,
                0.24,
                200.0,
                29.7,
                110.0,
                60300000.0,
                0.0,
                0.0,
            )
        )
    finally:
        table.close()


def _make_tts100_mdt(path: Path) -> None:
    """MDT-файл TTS100 (Transat, аналог dBase IV): RINGPOS/F0_MHZ/Q_K/..."""
    table = dbf.Table(
        str(path),
        "SETUPNUM N(3,0); RINGID N(2,0); RINGPOS N(3,0); TEMP N(6,2); "
        "SETPOINT N(6,2); F0_MHZ N(12,8); FL_MHZ N(12,8); F0L_MHZ N(12,8); "
        "Q_K N(9,3); R_OHMS N(9,3); C0_PF N(9,5); C1_FF N(10,6); L1_MH N(10,5)",
        codepage="cp866",
    )
    table.open(mode=dbf.READ_WRITE)
    try:
        # F0L_MHZ/FL_MHZ нулевые (как в реальных 010211-1a4/2209253) -
        # условные колонки не выводятся
        table.append(
            (
                1,
                0,
                3,
                49.98,
                50.0,
                9.99998509,
                0.0,
                0.0,
                246.016,
                6.35,
                1.93832,
                10.183019,
                24.87511,
            )
        )
        table.append(
            (
                1,
                0,
                4,
                49.98,
                50.0,
                9.99998388,
                0.0,
                0.0,
                251.692,
                6.25,
                1.920858,
                10.1207,
                25.028285,
            )
        )
        table.append(
            (
                1,
                0,
                5,
                49.97,
                50.0,
                9.99997748,
                0.0,
                0.0,
                298.509,
                5.31,
                1.939761,
                10.045198,
                25.216438,
            )
        )
    finally:
        table.close()


@pytest.fixture()
def kh7700_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """API-подключение к DBF-файлу данных KH7700."""
    dbf_file = tmp_path / "021224.DBF"
    _make_kh7700_dbf(dbf_file)
    yield from _make_env(tmp_path, monkeypatch, "kh7700", "dbf", dbf_file)


@pytest.fixture()
def tts100_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """API-подключение к MDT-файлу данных TTS100."""
    mdt_file = tmp_path / "2209253.MDT"
    _make_tts100_mdt(mdt_file)
    yield from _make_env(tmp_path, monkeypatch, "tts100", "dbf", mdt_file)


@pytest.fixture()
def mixed_folder_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """API-подключение к папке DBF с файлами разных систем (.mdt + .dbf)."""
    folder = tmp_path / "measurements"
    folder.mkdir()
    _make_kh7700_dbf(folder / "021224.DBF")
    _make_tts100_mdt(folder / "010211-1a4.MDT")
    yield from _make_env(tmp_path, monkeypatch, "mixed", "dbf", folder)


@pytest.fixture()
def w2200_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """API-подключение к MDB-файлу Saunders W2200.

    Saunders-файл с таблицами Crystal Data / Post Process Data нельзя
    сгенерировать в тесте (формат Jet); берется приложенный реальный файл
    измерений, при отсутствии - тест пропускается. Разбор данных Crystal
    Data покрывается unit-тестами parse_w2200_rows.
    """
    if not W2200_REAL.is_file():
        pytest.skip("реальный Saunders-файл 260815-1ch1.mdb недоступен")
    yield from _make_env(tmp_path, monkeypatch, "w2200", "mdb", W2200_REAL)


def _make_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    kind: str,
    file_path: Path,
):
    """Создает приложение с файловым подключением и возвращает TestClient."""
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    monkeypatch.setenv("UPLOAD_DIR", str(tmp_path / "uploads"))
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={"name": name, "kind": kind, "params": {"file_path": str(file_path)}},
        )
        assert resp.status_code == 201, resp.text
        yield {"client": client, "conn_id": resp.json()["id"], "file": file_path}
    get_settings.cache_clear()


# ---------------------------------------------------------------------------
# Сервисный слой: разбор основных параметров
# ---------------------------------------------------------------------------


def test_parse_kh7700_spur_attenuation() -> None:
    """Rsp1 KH7700 - ослабление нежелательного резонанса: -20*log10(R/SPUR)."""
    from app.services.file_sources import parse_kh7700_rows

    columns = ["XTALROW", "TEMP", "FS", "FL", "RS", "Q", "C0", "C1", "L", "DLD_RS1", "DLD_FS1"]
    rows = [
        {
            "XTALROW": "A1",
            "TEMP": -40.0,
            "FS": 59992991.4,
            "FL": 0.0,
            "RS": 52.31,
            "Q": 213.69,
            "C0": 3.53,
            "C1": 0.237,
            "L": 29.65,
            "DLD_RS1": 104.62,
            "DLD_FS1": 60100000.0,
        },
    ]
    parsed = parse_kh7700_rows(rows, columns)
    row = parsed[0]
    assert row.position == "A1"
    assert row.temp == -40.0
    assert row.freq == 59992991.4
    assert row.r == 52.31
    assert row.q == 213.69
    assert row.c0 == 3.53
    assert row.c1 == 0.237
    assert row.l == 29.65
    # Rsp1 = -20*log10(52.31/104.62) = 6.02 дБ
    assert row.rsp1 == pytest.approx(6.02, abs=0.05)
    assert row.frsp1 == 60100000.0


def test_parse_kh7700_fl_in_load() -> None:
    """Частота в нагрузке: FL берется, если FS пуст (Saunders(FR) -> SERIES)."""
    from app.services.file_sources import parse_kh7700_rows

    columns = ["XTALROW", "TEMP", "FS", "FL", "RS"]
    rows = [{"XTALROW": "B1", "TEMP": 25.0, "FS": 0.0, "FL": 12345.0, "RS": 10.0}]
    parsed = parse_kh7700_rows(rows, columns)
    assert parsed[0].freq == 12345.0


def test_parse_tts100_columns() -> None:
    """TTS100: RINGPOS/SETPOINT/F0_MHZ/Q_K/R_OHMS/C0_PF/C1_FF/L1_MH."""
    from app.services.file_sources import parse_tts100_rows

    columns = [
        "SETUPNUM",
        "RINGID",
        "RINGPOS",
        "TEMP",
        "SETPOINT",
        "F0_MHZ",
        "Q_K",
        "R_OHMS",
        "C0_PF",
        "C1_FF",
        "L1_MH",
    ]
    rows = [
        {
            "RINGPOS": 3,
            "SETPOINT": 50.0,
            "F0_MHZ": 9.99998509,
            "Q_K": 246.016,
            "R_OHMS": 6.35,
            "C0_PF": 1.93832,
            "C1_FF": 10.183019,
            "L1_MH": 24.87511,
        },
    ]
    parsed = parse_tts100_rows(rows, columns)
    row = parsed[0]
    assert row.position == "3"
    assert row.temp == 50.0
    assert row.freq == pytest.approx(9.99998509)
    assert row.q == 246.016
    assert row.r == 6.35
    assert row.c0 == 1.93832
    assert row.c1 == 10.183019
    assert row.l == 24.87511


def test_parse_w2200_ppm_to_freq() -> None:
    """W2200: частота из ppm к опорной (F = ppm*Fref/1e6)."""
    from app.services.file_sources import parse_w2200_rows

    columns = ["strCrystalID", "fSetTemperature", "fFrequencyPPM", "fC0", "fC1", "fL", "fRr"]
    rows = [
        {
            "strCrystalID": "A001",
            "fSetTemperature": 25.0,
            "fFrequencyPPM": 10.0,
            "fC0": 3.5e-12,
            "fC1": 1.0e-15,
            "fL": 1.2,
            "fRr": 6.5,
        },
    ]
    parsed = parse_w2200_rows(rows, columns, reference_freq=128000000.0)
    row = parsed[0]
    assert row.position == "A1"
    assert row.temp == 25.0
    # 10 ppm от 128 МГц = 1280 Гц; Saunders: ppm*Fref/1e6 -> Гц
    assert row.freq == pytest.approx(1280.0)
    assert row.r == 6.5


def test_to_float_skips_saunders_def() -> None:
    """Saunders DEF-пустое значение 1e+30 не попадает в основные параметры."""
    from app.services.file_sources import _to_float

    assert _to_float(1e30) is None
    assert _to_float(float("nan")) is None
    assert _to_float("   ") is None
    assert _to_float("52.31") == 52.31


def test_position_norm_strips_zeros() -> None:
    """A001 -> A1 (нормализация ведущих нулей Saunders)."""
    from app.services.file_sources import _position_norm

    assert _position_norm("A001") == "A1"
    assert _position_norm("B012") == "B12"
    assert _position_norm("  C3  ") == "C3"


# ---------------------------------------------------------------------------
# API: таблицы файла и основные параметры
# ---------------------------------------------------------------------------


def test_kh7700_api_tables_and_data(kh7700_env: dict) -> None:
    client, conn_id = kh7700_env["client"], kh7700_env["conn_id"]
    resp = client.get(f"/api/file-sources/{conn_id}/tables")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["file_type"] == "kh7700"
    assert any(t["name"] == "021224" for t in body["tables"])

    resp = client.get(f"/api/file-sources/{conn_id}/data", params={"table": "021224"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["table"] == "021224"
    assert data["total"] == 3
    assert len(data["parsed"]) == 3
    first = data["parsed"][0]
    assert first["position"] == "A1"
    assert first["temp"] == -40.0
    assert first["freq"] == pytest.approx(59992991.4)
    assert first["r"] == pytest.approx(52.31)
    assert first["q"] == pytest.approx(213.69)
    assert first["c0"] == pytest.approx(3.53)
    assert first["c1"] == pytest.approx(0.237)
    assert first["l"] == pytest.approx(29.65)
    assert first["rsp1"] == pytest.approx(6.02, abs=0.05)
    assert first["frsp1"] == pytest.approx(60100000.0)
    # Сортировка по позиции, затем температуре (A1 -40 -> A1 25 -> A2)
    positions = [(row["position"], row["temp"]) for row in data["parsed"]]
    assert positions == [("A1", -40.0), ("A1", 25.0), ("A2", -40.0)]


def test_tts100_api_data(tts100_env: dict) -> None:
    client, conn_id = tts100_env["client"], tts100_env["conn_id"]
    resp = client.get(f"/api/file-sources/{conn_id}/tables")
    assert resp.status_code == 200, resp.text
    assert resp.json()["file_type"] == "tts100"

    resp = client.get(f"/api/file-sources/{conn_id}/data", params={"table": "2209253"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["total"] == 3
    first = data["parsed"][0]
    assert first["position"] == "3"
    assert first["temp"] == 50.0
    assert first["freq"] == pytest.approx(9.99998509)
    assert first["q"] == pytest.approx(246.016)
    assert first["r"] == pytest.approx(6.35)


def test_w2200_api_tables(w2200_env: dict) -> None:
    client, conn_id = w2200_env["client"], w2200_env["conn_id"]
    resp = client.get(f"/api/file-sources/{conn_id}/tables")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["file_type"] == "w2200"
    names = [t["name"] for t in body["tables"]]
    assert any("Crystal Data" in name for name in names)


def test_api_table_missing(tts100_env: dict) -> None:
    client, conn_id = tts100_env["client"], tts100_env["conn_id"]
    resp = client.get(f"/api/file-sources/{conn_id}/data", params={"table": "No Such Table"})
    assert resp.status_code == 404, resp.text
    assert resp.json()["error"]["code"] == "file_sources_table_missing"


def test_detect_file_type_by_columns() -> None:
    """Тип файла определяется по сигнатуре колонок (не по расширению)."""
    from app.services.file_sources import detect_file_type_by_columns

    assert detect_file_type_by_columns(["RINGPOS", "F0_MHZ", "Q_K"]) == "tts100"
    assert detect_file_type_by_columns(["XTALROW", "TEMP", "FS", "RS"]) == "kh7700"
    assert (
        detect_file_type_by_columns(["strCrystalID", "fSetTemperature", "fFrequencyPPM"]) == "w2200"
    )
    assert detect_file_type_by_columns(["ID", "NAME", "VALUE"]) is None


def test_mixed_folder_tables_and_data(mixed_folder_env: dict) -> None:
    """Папка DBF с файлами разных систем: тип по каждой таблице, а не по папке.

    Сценарий: подключение папкой (в пути нет .mdt/.dbf расширения) - раньше
    file_type определялся None и parsed был пуст («нет строк данных
    измерений»). Теперь тип берется по сигнатуре колонок каждой таблицы.
    """
    client, conn_id = mixed_folder_env["client"], mixed_folder_env["conn_id"]
    resp = client.get(f"/api/file-sources/{conn_id}/tables")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    types = {t["name"]: t["file_type"] for t in body["tables"]}
    assert types == {"010211-1a4": "tts100", "021224": "kh7700"}

    # Данные MDT-таблицы из папки: parsed не пуст
    resp = client.get(f"/api/file-sources/{conn_id}/data", params={"table": "010211-1a4"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["file_type"] == "tts100"
    assert data["total"] == 3
    assert len(data["parsed"]) == 3
    first = data["parsed"][0]
    assert first["position"] == "3"
    assert first["temp"] == 50.0
    assert first["freq"] == pytest.approx(9.99998509)

    # Данные DBF-таблицы из той же папки тоже разбираются
    resp = client.get(f"/api/file-sources/{conn_id}/data", params={"table": "021224"})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["file_type"] == "kh7700"
    assert len(data["parsed"]) == 3
    assert data["parsed"][0]["position"] == "A1"


def test_data_without_table_picks_detectable_one(mixed_folder_env: dict) -> None:
    """/data без table: первая таблица определяется по колонкам и разбирается."""
    client, conn_id = mixed_folder_env["client"], mixed_folder_env["conn_id"]
    resp = client.get(f"/api/file-sources/{conn_id}/data")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["file_type"] in ("tts100", "kh7700")
    assert len(data["parsed"]) > 0


def test_tts100_extra_columns_hidden_when_zero(tts100_env: dict) -> None:
    """MDT: F0L_MHZ/FL_MHZ не выводятся, если все значения нулевые."""
    client, conn_id = tts100_env["client"], tts100_env["conn_id"]
    resp = client.get(f"/api/file-sources/{conn_id}/data")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["extra_columns"] == []
    for row in data["parsed"]:
        assert row["extra"] == {}


def test_tts100_extra_columns_shown_when_nonzero(tts100_env: dict) -> None:
    """MDT: F0L_MHZ/FL_MHZ выводятся, если хотя бы в части строк не ноль."""
    from app.services.file_sources import parse_tts100_rows, tts100_extra_columns

    columns = ["RINGPOS", "SETPOINT", "F0_MHZ", "FL_MHZ", "F0L_MHZ", "R_OHMS", "Q_K"]
    rows = [
        {"RINGPOS": 3, "SETPOINT": 50.0, "F0_MHZ": 9.99998509, "FL_MHZ": 0.0, "F0L_MHZ": 0.0},
        {
            "RINGPOS": 4,
            "SETPOINT": 50.0,
            "F0_MHZ": 9.99998388,
            "FL_MHZ": 9.99991007,
            "F0L_MHZ": 0.0,
        },
        {
            "RINGPOS": 5,
            "SETPOINT": 50.0,
            "F0_MHZ": 9.99997748,
            "FL_MHZ": 0.0,
            "F0L_MHZ": 9.99997001,
        },
    ]
    extra = tts100_extra_columns(rows, columns)
    assert set(extra) == {"FL_MHZ", "F0L_MHZ"}
    parsed = parse_tts100_rows(rows, columns, extra_cols=extra)
    # первая строка: обе условные колонки нулевые (показаны как 0)
    assert parsed[0].extra == {"F0L_MHZ": 0.0, "FL_MHZ": 0.0}
    assert parsed[1].extra["FL_MHZ"] == pytest.approx(9.99991007)
    assert parsed[2].extra["F0L_MHZ"] == pytest.approx(9.99997001)


def test_kh7700_extra_columns_fl_and_sscan(kh7700_env: dict) -> None:
    """DBF: FL и SSCAN_FS1/SSCAN_RS1 выводятся при ненулевых значениях части строк."""
    client, conn_id = kh7700_env["client"], kh7700_env["conn_id"]
    resp = client.get(f"/api/file-sources/{conn_id}/data")
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert set(data["extra_columns"]) == {"FL", "SSCAN_FS1", "SSCAN_RS1"}
    # A1(-40): SSCAN_FS1=60400000, SSCAN_RS1=200, FL=0 -> None
    a1 = [row for row in data["parsed"] if row["position"] == "A1" and row["temp"] == -40.0][0]
    assert a1["extra"]["SSCAN_FS1"] == pytest.approx(60400000.0)
    assert a1["extra"]["SSCAN_RS1"] == pytest.approx(200.0)
    assert a1["extra"]["FL"] == 0.0
    # A2(-40): FL=59988021 ненулевой
    a2 = [row for row in data["parsed"] if row["position"] == "A2"][0]
    assert a2["extra"]["FL"] == pytest.approx(59988021.0)


def test_kh7700_extra_columns_all_zero_hidden() -> None:
    """DBF: условные колонки не выводятся, если все значения нулевые."""
    from app.services.file_sources import kh7700_extra_columns

    columns = ["XTALROW", "TEMP", "FS", "FL", "RS", "SSCAN_FS1", "SSCAN_RS1"]
    rows = [
        {"XTALROW": "A1", "TEMP": -40.0, "FS": 60000000.0, "FL": 0.0, "RS": 55.0},
        {"XTALROW": "A2", "TEMP": -40.0, "FS": 60000000.0, "FL": 0.0, "RS": 55.0},
    ]
    assert kh7700_extra_columns(rows, columns) == []


def test_api_kind_unsupported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Нефайловое подключение отклоняется с понятной ошибкой."""
    import sqlite3

    db_file = tmp_path / "plain.db"
    conn = sqlite3.connect(db_file)
    try:
        conn.executescript("CREATE TABLE t (x INTEGER);")
        conn.commit()
    finally:
        conn.close()

    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={"name": "plain", "kind": "sqlite", "params": {"file_path": str(db_file)}},
        )
        assert resp.status_code == 201, resp.text
        conn_id = resp.json()["id"]
        resp = client.get(f"/api/file-sources/{conn_id}/tables")
        assert resp.status_code == 400, resp.text
        assert resp.json()["error"]["code"] == "file_sources_kind_unsupported"
    get_settings.cache_clear()
