"""Тесты просмотра файлов измерений с установок (Этап 20).

Структура фикстуры повторяет паттерн Temperature_Measure (DashBoard_New,
база coordinator): machines/saunders/files + таблицы данных по типу
установки (KH7700, KH7700_archive, crystal data_archive,
tch2200_measurement_data). Проверяются выборки по паттерну File_Select.py
(фильтр установки через machines.Name -> IP), карточка файла, строки
данных (включая архивную таблицу и ТЧХ2200 по msk_name/RunId) и
формирование файла с выборкой по filename/file_id/machine_name/machine_type.
"""

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_app

SCHEMA = """
CREATE TABLE machines (
    ID INTEGER PRIMARY KEY,
    Name TEXT NOT NULL,
    Function TEXT,
    IP TEXT,
    Type TEXT,
    Serial_N TEXT,
    M_Type TEXT,
    PoverKa INTEGER,
    Call_Date TEXT
);
CREATE TABLE saunders (
    File_ID INTEGER PRIMARY KEY,
    FileName TEXT,
    Date TEXT,
    Machine TEXT,
    Archive INTEGER
);
CREATE TABLE files (
    ID INTEGER PRIMARY KEY,
    Name TEXT,
    Machine_Type INTEGER,
    Archive INTEGER,
    Size INTEGER
);
CREATE TABLE KH7700 (
    ID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    XTALROW TEXT,
    Temp REAL,
    FS REAL,
    FL REAL,
    R REAL,
    C0 REAL,
    C1 REAL,
    Q REAL,
    L REAL,
    RR REAL
);
CREATE TABLE KH7700_archive (
    ID INTEGER PRIMARY KEY,
    File_ID INTEGER,
    XTALROW TEXT,
    Temp REAL,
    FS REAL
);
CREATE TABLE "crystal data" (
    strCrystalID TEXT,
    File_ID INTEGER,
    fFrequencyPPM REAL
);
CREATE TABLE "crystal data_archive" (
    strCrystalID TEXT,
    File_ID INTEGER,
    fFrequencyPPM REAL
);
CREATE TABLE tch2200_measurement_data (
    ID INTEGER PRIMARY KEY,
    msk_name TEXT,
    RunId INTEGER,
    File_ID INTEGER,
    Position INTEGER,
    TemperatureSetPoint REAL
);
INSERT INTO machines VALUES
    (1, 'Установка KH-1', 'Measure', '192.168.1.10', 'KH7700', 'SN001', 'A', 365, '2026-06-01'),
    (2, 'Установка KH-2', 'Measure', '192.168.1.11', 'KH7700', 'SN002', 'A', 120, '2026-03-01'),
    (3, 'Сервер Saunders', 'Archive', '192.168.1.50', 'Saunders', 'SN003', 'B', NULL, NULL),
    (4, 'Стенд ТЧХ', 'Measure', '192.168.1.12', 'ТЧХ2200', 'SN004', 'C', NULL, NULL);
INSERT INTO saunders VALUES
    (101, 'A100.db', '2026-01-10', '192.168.1.10', 0),
    (102, 'A200.db', '2026-01-11', '192.168.1.11', 0),
    (103, 'S300.db', '2026-01-12', '192.168.1.50', 1),
    (104, 'MSK_104.db', '2026-01-13', '192.168.1.12', 0),
    (105, 'A150.db', '2026-01-14', '192.168.1.10', 0);
INSERT INTO files VALUES
    (101, 'A100.db', 1, 0, 1234),
    (102, 'A200.db', 2, 0, 2345),
    (103, 'S300.db', 3, 1, 3456),
    (104, 'MSK_104.db', 4, 0, 4567),
    (105, 'A150.db', 1, 0, 1500);
INSERT INTO KH7700 VALUES
    (1, 101, 'R1', 25.0, 1000000.0, 999998.0, 12.5, 3.1, 0.02, 1000, 0.003, 6),
    (2, 101, 'R2', 25.0, 1000100.0, 999900.0, 12.6, 3.1, 0.02, 1001, 0.003, 6),
    (3, 101, 'R3', 85.0, 1000500.0, 999950.0, 13.0, 3.2, 0.02, 900, 0.003, 6),
    (4, 102, 'R1', 25.0, 2000000.0, 1999980.0, 20.0, 4.0, 0.01, 1200, 0.002, 8),
    (5, 102, 'R2', 85.0, 2000100.0, 1999900.0, 20.5, 4.0, 0.01, 1150, 0.002, 8),
    (6, 105, 'R1', 25.0, 1500000.0, 1499990.0, 15.0, 3.5, 0.02, 1100, 0.0025, 7);
INSERT INTO KH7700_archive VALUES
    (1, 102, 'R1-ARCH', 25.0, 111.0);
INSERT INTO "crystal data" VALUES
    ('XL001', 103, 10.0);
INSERT INTO "crystal data_archive" VALUES
    ('XL001', 103, 11.0),
    ('XL002', 103, 12.0);
INSERT INTO tch2200_measurement_data VALUES
    (1, 'MSK', 104, NULL, 1, 25.0),
    (2, 'MSK', 104, NULL, 2, 85.0),
    (3, 'MSK', 105, NULL, 1, 25.0);
"""


def _prepare_measure_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def measure_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    measure_db = tmp_path / "coordinator.db"
    _prepare_measure_db(measure_db)
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    app = create_app()
    with TestClient(app) as client:
        resp = client.post(
            "/api/connections",
            json={"name": "measure", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
        )
        assert resp.status_code == 201, resp.text
        yield {"client": client, "conn_id": resp.json()["id"], "db": measure_db}
    get_settings.cache_clear()


def test_machines_list_only_measure_sorted(measure_env: dict) -> None:
    resp = measure_env["client"].get(f"/api/measure-files/{measure_env['conn_id']}/machines")
    assert resp.status_code == 200, resp.text
    items = resp.json()["items"]
    # Function='Measure' - как combobox «Установка» в Temperature_Measure
    assert [item["name"] for item in items] == [
        "Стенд ТЧХ",
        "Установка KH-1",
        "Установка KH-2",
    ]
    first = items[1]
    assert first["type"] == "KH7700"
    assert first["serial_n"] == "SN001"
    assert first["ip"] == "192.168.1.10"


def test_file_list_desc_with_machine_fields(measure_env: dict) -> None:
    resp = measure_env["client"].get(f"/api/measure-files/{measure_env['conn_id']}/files")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 5
    # ORDER BY File_ID DESC - новые файлы первыми (File_Select.py)
    assert [item["file_id"] for item in body["items"]] == [105, 104, 103, 102, 101]
    sample = next(item for item in body["items"] if item["file_id"] == 101)
    assert sample["filename"] == "A100.db"
    assert sample["machine_name"] == "Установка KH-1"
    assert sample["machine_type"] == "KH7700"
    assert sample["machine_serial"] == "SN001"
    # типы установок для фильтра
    assert set(body["machine_types"]) == {"KH7700", "Saunders", "ТЧХ2200"}


def test_file_list_sort_order(measure_env: dict) -> None:
    """Задача 7: сортировка журнала по File_ID - прямая и обратная."""
    base = f"/api/measure-files/{measure_env['conn_id']}/files"
    client = measure_env["client"]

    # по умолчанию (без параметра) - обратная: новые файлы первыми
    resp = client.get(base)
    assert resp.status_code == 200, resp.text
    ids = [item["file_id"] for item in resp.json()["items"]]
    assert ids == [105, 104, 103, 102, 101]

    # sort_order=desc - то же самое явно
    resp = client.get(base, params={"sort_order": "desc"})
    assert [item["file_id"] for item in resp.json()["items"]] == [105, 104, 103, 102, 101]

    # sort_order=asc - прямая сортировка по возрастанию File_ID
    resp = client.get(base, params={"sort_order": "asc"})
    ids = [item["file_id"] for item in resp.json()["items"]]
    assert ids == [101, 102, 103, 104, 105]

    # сортировка действует и при пагинации: вторая страница по 2 файла
    resp = client.get(base, params={"sort_order": "asc", "page": 2, "page_size": 2})
    assert [item["file_id"] for item in resp.json()["items"]] == [103, 104]

    # сортировка сочетается с фильтром по установке
    resp = client.get(base, params={"sort_order": "asc", "machine_name": "Установка KH-1"})
    assert [item["file_id"] for item in resp.json()["items"]] == [101, 105]

    # недопустимое значение отклоняется (422)
    resp = client.get(base, params={"sort_order": "random"})
    assert resp.status_code == 422


# Задача 7.1: журнал с строковой колонкой File_ID (TEXT/VARCHAR, как в
# исходной базе Saunders после переноса в приемник). Разреженные номера
# воспроизводят базу пользователя: 27/37/40 в начале, серия 112224-112226.
TEXT_FILE_IDS = [1, 5, 27, 37, 40, 101, 205, 333, 777, 1201, 5040, 112224, 112225, 112226]

SCHEMA_TEXT_FILE_ID = """
CREATE TABLE machines (
    ID INTEGER PRIMARY KEY,
    Name TEXT NOT NULL,
    Function TEXT,
    IP TEXT,
    Type TEXT,
    Serial_N TEXT,
    M_Type TEXT,
    PoverKa INTEGER,
    Call_Date TEXT
);
-- File_ID строкой: ORDER BY без приведения сортирует лексикографически
CREATE TABLE saunders (
    File_ID TEXT,
    FileName TEXT,
    Date TEXT,
    Machine TEXT,
    Archive INTEGER
);
CREATE TABLE files (
    ID TEXT PRIMARY KEY,
    Name TEXT,
    Machine_Type TEXT,
    Archive INTEGER,
    Size INTEGER
);
CREATE TABLE KH7700 (
    ID INTEGER PRIMARY KEY,
    File_ID TEXT,
    XTALROW TEXT,
    Temp REAL
);
"""


@pytest.fixture()
def measure_text_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    measure_db = tmp_path / "coordinator_text.db"
    conn = sqlite3.connect(measure_db)
    try:
        conn.executescript(SCHEMA_TEXT_FILE_ID)
        conn.execute(
            "INSERT INTO machines VALUES (1, 'Установка KH-1', 'Measure', "
            "'192.168.1.10', 'KH7700', 'SN001', 'A', 365, '2026-06-01')"
        )
        for i in TEXT_FILE_IDS:
            conn.execute(
                "INSERT INTO saunders VALUES (?, ?, '2026-01-10', '192.168.1.10', 0)",
                (str(i), f"file_{i}.db"),
            )
            conn.execute(
                "INSERT INTO files VALUES (?, ?, 'KH7700', 0, 1000)",
                (str(i), f"file_{i}.db"),
            )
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
            json={"name": "measure-text", "kind": "sqlite", "params": {"file_path": str(measure_db)}},
        )
        assert resp.status_code == 201, resp.text
        yield {"client": client, "conn_id": resp.json()["id"]}
    get_settings.cache_clear()


def test_file_list_sort_text_file_id(measure_text_env: dict) -> None:
    """Задача 7.1: числовой порядок File_ID, даже если колонка строковая.

    Без приведения к числу обратная сортировка лексикографическая: в начале
    журнала оказываются короткие номера из начала БД (27/37/40), а новые
    файлы (112225/112226) уходят ниже - «строки-артефакты».
    """
    base = f"/api/measure-files/{measure_text_env['conn_id']}/files"
    client = measure_text_env["client"]
    expected_desc = sorted(TEXT_FILE_IDS, reverse=True)

    # обратная сортировка: новые файлы первыми, низкие номера - в конце
    resp = client.get(base, params={"sort_order": "desc", "page_size": 50})
    assert resp.status_code == 200, resp.text
    ids = [int(item["file_id"]) for item in resp.json()["items"]]
    assert ids == expected_desc

    # прямая сортировка: по возрастанию чисел, а не строк
    resp = client.get(base, params={"sort_order": "asc", "page_size": 50})
    ids = [int(item["file_id"]) for item in resp.json()["items"]]
    assert ids == sorted(TEXT_FILE_IDS)

    # артефактов нет: страница убывания начинается с новых файлов
    resp = client.get(base, params={"sort_order": "desc", "page_size": 5})
    ids = [int(item["file_id"]) for item in resp.json()["items"]]
    assert ids == [112226, 112225, 112224, 5040, 1201]

    # пагинация: страницы не пересекаются и не теряют строки (все 14 файлов)
    seen: list[int] = []
    page = 1
    while True:
        resp = client.get(
            base, params={"sort_order": "desc", "page_size": 5, "page": page}
        )
        items = [int(item["file_id"]) for item in resp.json()["items"]]
        if not items:
            break
        seen.extend(items)
        page += 1
    assert seen == expected_desc

    # прямая + пагинация: зеркальный порядок
    resp = client.get(base, params={"sort_order": "asc", "page_size": 5, "page": 3})
    ids = [int(item["file_id"]) for item in resp.json()["items"]]
    assert ids == sorted(TEXT_FILE_IDS)[10:15]

    # повторное переключение туда-обратно дает стабильный результат
    for order in ("desc", "asc", "desc", "asc"):
        resp = client.get(base, params={"sort_order": order, "page_size": 50})
        ids = [int(item["file_id"]) for item in resp.json()["items"]]
        expected = sorted(TEXT_FILE_IDS, reverse=(order == "desc"))
        assert ids == expected, f"sort_order={order}"


def test_file_list_text_file_id_filter_and_detail(measure_text_env: dict) -> None:
    """Фильтр по File_ID и карточка файла работают при строковой колонке."""
    base = f"/api/measure-files/{measure_text_env['conn_id']}/files"
    client = measure_text_env["client"]

    resp = client.get(base, params={"file_id": "112226"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert [str(item["file_id"]) for item in body["items"]] == ["112226"]

    resp = client.get(f"{base}/112226")
    assert resp.status_code == 200, resp.text
    assert resp.json()["filename"] == "file_112226.db"


# Задача 7.2: журнал нескольких установок - File_ID повторяется (у каждой
# установки свой счетчик), колонка строковая. Воспроизводит базу
# пользователя: короткие номера из начала БД (27/37/40) у двух установок
# плюс новые шестизначные файлы (112224-112226).
DUP_JOURNAL_ROWS = [
    ("27", "file_27_A.db", "2026-01-01", "192.168.1.10"),
    ("27", "file_27_B.db", "2026-01-02", "192.168.1.11"),
    ("37", "file_37_A.db", "2026-01-03", "192.168.1.10"),
    ("40", "file_40_A.db", "2026-01-04", "192.168.1.10"),
    ("112224", "file_112224_A.db", "2026-12-10", "192.168.1.10"),
    ("112225", "file_112225_A.db", "2026-12-11", "192.168.1.10"),
    ("112225", "file_112225_B.db", "2026-12-11", "192.168.1.11"),
    ("112226", "file_112226_B.db", "2026-12-12", "192.168.1.11"),
]


@pytest.fixture()
def measure_dup_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict:
    measure_db = tmp_path / "coordinator_dup.db"
    conn = sqlite3.connect(measure_db)
    try:
        conn.executescript(SCHEMA_TEXT_FILE_ID)
        conn.execute(
            "INSERT INTO machines VALUES (1, 'Установка S-1', 'Measure', "
            "'192.168.1.10', 'Saunders', 'SN001', 'A', 365, '2026-06-01')"
        )
        conn.execute(
            "INSERT INTO machines VALUES (2, 'Установка S-2', 'Measure', "
            "'192.168.1.11', 'Saunders', 'SN002', 'A', 365, '2026-06-01')"
        )
        seen_files: set[str] = set()
        for file_id, filename, date, machine in DUP_JOURNAL_ROWS:
            conn.execute(
                "INSERT INTO saunders VALUES (?, ?, ?, ?, 0)",
                (file_id, filename, date, machine),
            )
            # files.ID - первичный ключ: метаданные пишем один раз на
            # уникальный File_ID (журнал saunders дубли разрешает)
            if file_id not in seen_files:
                seen_files.add(file_id)
                conn.execute(
                    "INSERT INTO files VALUES (?, ?, 'KH7700', 0, 1000)",
                    (file_id, filename),
                )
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
            json={
                "name": "measure-dup",
                "kind": "sqlite",
                "params": {"file_path": str(measure_db)},
            },
        )
        assert resp.status_code == 201, resp.text
        yield {"client": client, "conn_id": resp.json()["id"]}
    get_settings.cache_clear()


# Ожидаемый порядок журнала: числовое убывание File_ID, при равных значениях
# детерминированный добор по FileName (asc). Пара (file_id, filename).
DUP_EXPECTED_DESC = [
    ("112226", "file_112226_B.db"),
    ("112225", "file_112225_A.db"),
    ("112225", "file_112225_B.db"),
    ("112224", "file_112224_A.db"),
    ("40", "file_40_A.db"),
    ("37", "file_37_A.db"),
    ("27", "file_27_A.db"),
    ("27", "file_27_B.db"),
]
# Прямой порядок - не реверс убывания: добор при равных File_ID остается
# по возрастанию FileName в обоих направлениях
DUP_EXPECTED_ASC = [
    ("27", "file_27_A.db"),
    ("27", "file_27_B.db"),
    ("37", "file_37_A.db"),
    ("40", "file_40_A.db"),
    ("112224", "file_112224_A.db"),
    ("112225", "file_112225_A.db"),
    ("112225", "file_112225_B.db"),
    ("112226", "file_112226_B.db"),
]


def test_file_list_sort_dup_file_id_pagination(measure_dup_env: dict) -> None:
    """Задача 7.2: повторяющиеся File_ID - порядок и пагинация детерминированы.

    Журнал объединяет файлы двух установок, File_ID повторяется (27 и
    112225 у обеих). Равные значения File_ID при пагинации OFFSET без
    полных ключей сортировки повторялись на соседних страницах или
    пропускались - «артефактных строк становится больше при каждом
    следующем нажатии». Дополнительные ключи (FileName, Date, Machine,
    Archive) дают строгий порядок: страницы не пересекаются и не теряют
    строки.
    """
    base = f"/api/measure-files/{measure_dup_env['conn_id']}/files"
    client = measure_dup_env["client"]

    def fetch(**params):
        resp = client.get(base, params=params)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def pairs(body):
        return [(str(item["file_id"]), item["filename"]) for item in body["items"]]

    # обратная сортировка целиком: числовое убывание, равные File_ID - по
    # имени файла; артефактов (коротких номеров в начале) нет
    assert pairs(fetch(sort_order="desc", page_size=50)) == DUP_EXPECTED_DESC

    # прямая сортировка целиком: точное зеркало
    assert pairs(fetch(sort_order="asc", page_size=50)) == DUP_EXPECTED_ASC

    # пагинация по 3 строки: страницы складываются в точную
    # последовательность без дублей и пропусков
    seen = []
    page = 1
    while True:
        body = fetch(sort_order="desc", page_size=3, page=page)
        items = pairs(body)
        if not items:
            break
        seen.extend(items)
        page += 1
    assert seen == DUP_EXPECTED_DESC

    # пагинация в прямом порядке - то же зеркально
    seen = []
    page = 1
    while True:
        body = fetch(sort_order="asc", page_size=3, page=page)
        items = pairs(body)
        if not items:
            break
        seen.extend(items)
        page += 1
    assert seen == DUP_EXPECTED_ASC

    # многократные переключения сортировки туда-обратно: стабильный
    # результат, артефактные строки не накапливаются
    for order in ("desc", "asc", "desc", "asc", "desc"):
        body = fetch(sort_order=order, page_size=4)
        expected = (
            DUP_EXPECTED_DESC if order == "desc" else DUP_EXPECTED_ASC
        )
        assert pairs(body) == expected[:4], f"sort_order={order}"

    # равные File_ID из разных установок не склеиваются в одну строку:
    # каждая строка журнала (файл своей установки) присутствует
    body = fetch(sort_order="desc", page_size=50)
    assert body["total"] == len(DUP_JOURNAL_ROWS)
    assert len(body["items"]) == len(DUP_JOURNAL_ROWS)


def test_file_id_sorts_tie_breakers() -> None:
    """Задача 7.2: состав ключей ORDER BY журнала по File_ID.

    Строковая колонка: CAST + сама колонка + дополнительные ключи
    (FileName/Date/Machine/Archive, asc). Числовая колонка: без CAST,
    ключи сортировки прежние плюс дополнительные. Семейство None
    обрабатывается как строковое (числовой порядок важнее).
    """
    from app.services.measure_files import _file_id_sorts
    from app.services.sql_dialect import RawOrder

    # строковая колонка: приведение + колонка + доборы
    sorts = _file_id_sorts(
        "mysql",
        "File_ID",
        "text",
        "desc",
        ("FileName", "Date", "Machine", "Archive"),
    )
    assert len(sorts) == 6
    cast_key, file_id_key = sorts[0], sorts[1]
    assert isinstance(cast_key[0], RawOrder)
    assert cast_key[0].sql == "CAST(`File_ID` AS SIGNED)"
    assert cast_key[1] == "desc"
    assert file_id_key == ("File_ID", "desc")
    assert sorts[2:] == [
        ("FileName", "asc"),
        ("Date", "asc"),
        ("Machine", "asc"),
        ("Archive", "asc"),
    ]

    # числовая колонка: CAST нет, порядок прежний + доборы
    sorts = _file_id_sorts(
        "sqlite", "File_ID", "integer", "asc", ("FileName", "Date")
    )
    assert sorts == [("File_ID", "asc"), ("FileName", "asc"), ("Date", "asc")]

    # семейство не определено - трактуется как строковое
    sorts = _file_id_sorts("sqlite", "File_ID", None, "desc", ())
    assert isinstance(sorts[0][0], RawOrder)
    assert sorts[0][0].sql == 'CAST("File_ID" AS INTEGER)'
    assert sorts[1] == ("File_ID", "desc")

    # добор, совпадающий с File_ID, не дублируется
    sorts = _file_id_sorts("mysql", "File_ID", "text", "asc", ("File_ID",))
    assert [key[1] for key in sorts] == ["asc", "asc"]
    assert all(not isinstance(key[0], RawOrder) for key in sorts[1:])


def test_file_list_filters(measure_env: dict) -> None:
    base = f"/api/measure-files/{measure_env['conn_id']}/files"
    client = measure_env["client"]

    # по установке (machines.Name -> IP, как WHERE Machine=<IP>)
    resp = client.get(base, params={"machine_name": "Установка KH-1"})
    assert [item["file_id"] for item in resp.json()["items"]] == [105, 101]

    # по типу установки (обе KH7700-машины)
    resp = client.get(base, params={"machine_type": "KH7700"})
    assert [item["file_id"] for item in resp.json()["items"]] == [105, 102, 101]

    # по части имени файла
    resp = client.get(base, params={"filename": "A1"})
    assert [item["file_id"] for item in resp.json()["items"]] == [105, 101]

    # по file_id
    resp = client.get(base, params={"file_id": "102"})
    assert [item["file_id"] for item in resp.json()["items"]] == [102]

    # несуществующая установка - пустой результат
    resp = client.get(base, params={"machine_name": "Нет такой"})
    assert resp.json()["total"] == 0

    # пагинация
    resp = client.get(base, params={"page": 1, "page_size": 2})
    body = resp.json()
    assert body["total"] == 5
    assert [item["file_id"] for item in body["items"]] == [105, 104]
    resp = client.get(base, params={"page": 2, "page_size": 2})
    assert [item["file_id"] for item in resp.json()["items"]] == [103, 102]


def test_file_detail(measure_env: dict) -> None:
    conn_id = measure_env["conn_id"]
    resp = measure_env["client"].get(f"/api/measure-files/{conn_id}/files/101")
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert detail["file_id"] == 101
    assert detail["filename"] == "A100.db"
    assert detail["size"] == 1234
    assert detail["machine"]["serial_n"] == "SN001"
    assert detail["machine"]["poverka"] == 365
    assert detail["machine_type"] == "KH7700"
    assert detail["data_table"] == "KH7700"
    assert detail["data_rows_total"] == 3
    # 404 для неизвестного файла
    resp = measure_env["client"].get(f"/api/measure-files/{conn_id}/files/999")
    assert resp.status_code == 404


def test_file_rows_kh7700(measure_env: dict) -> None:
    conn_id = measure_env["conn_id"]
    resp = measure_env["client"].get(f"/api/measure-files/{conn_id}/files/101/rows")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["table"] == "KH7700"
    assert body["total"] == 3
    assert body["columns"][0] == "ID"  # ORDER BY ID (Make_Measure.table_config)
    assert body["rows"][0]["XTALROW"] == "R1"
    assert body["rows"][0]["FS"] == 1000000.0
    # пагинация строк данных
    resp = measure_env["client"].get(
        f"/api/measure-files/{conn_id}/files/101/rows",
        params={"page": 2, "page_size": 2},
    )
    assert resp.json()["total"] == 3
    assert len(resp.json()["rows"]) == 1


def test_file_rows_archive_table_used(measure_env: dict) -> None:
    """Archive<>0 -> архивная таблица данных (как в Temperature_Measure)."""
    conn_id = measure_env["conn_id"]
    resp = measure_env["client"].get(f"/api/measure-files/{conn_id}/files/103/rows")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["table"] == "crystal data_archive"
    assert body["table_kind"] == "archive"
    assert body["total"] == 2


def test_file_rows_tch2200_by_filename(measure_env: dict) -> None:
    """ТЧХ2200: выборка по msk_name + RunId из имени файла 'MSK_104.db'."""
    conn_id = measure_env["conn_id"]
    resp = measure_env["client"].get(f"/api/measure-files/{conn_id}/files/104/rows")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["table"] == "tch2200_measurement_data"
    assert body["total"] == 2
    assert {row["RunId"] for row in body["rows"]} == {104}


def test_file_rows_unknown_machine_type(measure_env: dict) -> None:
    conn = sqlite3.connect(measure_env["db"])
    try:
        conn.executescript(
            """
            INSERT INTO machines VALUES (5, 'Кастом', 'Measure', '192.168.1.60', 'CustomType', 'SN005', 'D', NULL, NULL);
            INSERT INTO saunders VALUES (106, 'custom.db', '2026-01-15', '192.168.1.60', 0);
            """
        )
        conn.commit()
    finally:
        conn.close()
    conn_id = measure_env["conn_id"]
    resp = measure_env["client"].get(f"/api/measure-files/{conn_id}/files/106/rows")
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "measure_files_type_unknown"


def test_export_csv_with_filters(measure_env: dict) -> None:
    """Формирование файла: выборка по machine_name (установка KH-1)."""
    conn_id = measure_env["conn_id"]
    resp = measure_env["client"].post(
        f"/api/measure-files/{conn_id}/export",
        json={"machine_name": "Установка KH-1", "format": "csv", "include_rows": True},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/csv")
    assert "measure_data" in resp.headers["content-disposition"]
    text = resp.content.decode("utf-8-sig")
    lines = [line for line in text.splitlines() if line]
    header = lines[0].split(",")
    assert header[:4] == ["File_ID", "FileName", "Machine_Name", "Machine_Type"]
    # только файлы установки KH-1 (101 + 105), строки данных обоих файлов
    assert len(lines) == 1 + 3 + 1  # заголовок + 3 строки A100 + 1 строка A150
    assert any("A100.db" in line for line in lines[1:])
    assert all("A200.db" not in line for line in lines)
    assert any("Установка KH-1" in line for line in lines[1:])


def test_export_csv_by_filename_and_file_id_and_type(measure_env: dict) -> None:
    conn_id = measure_env["conn_id"]
    client = measure_env["client"]

    # по части имени файла
    resp = client.post(
        f"/api/measure-files/{conn_id}/export", json={"filename": "A20", "include_rows": True}
    )
    assert resp.status_code == 200, resp.text
    text = resp.content.decode("utf-8-sig")
    assert "A200.db" in text
    assert "A100.db" not in text

    # по file_id
    resp = client.post(
        f"/api/measure-files/{conn_id}/export", json={"file_id": 102, "include_rows": True}
    )
    text = resp.content.decode("utf-8-sig")
    assert "A200.db" in text and "A100.db" not in text

    # по типу установки Saunders -> архивная таблица crystal data_archive
    resp = client.post(f"/api/measure-files/{conn_id}/export", json={"machine_type": "Saunders"})
    assert resp.status_code == 200, resp.text
    text = resp.content.decode("utf-8-sig")
    assert "S300.db" in text
    assert "strCrystalID" in text  # колонки данных архива
    assert "A100.db" not in text

    # ничего не найдено по фильтрам
    resp = client.post(f"/api/measure-files/{conn_id}/export", json={"filename": "нет-такого"})
    assert resp.status_code == 404
    assert resp.json()["error"]["code"] == "measure_files_empty"


def test_export_list_only_and_xlsx(measure_env: dict) -> None:
    conn_id = measure_env["conn_id"]
    client = measure_env["client"]

    # только список файлов, без строк данных
    resp = client.post(
        f"/api/measure-files/{conn_id}/export",
        json={"machine_type": "KH7700", "include_rows": False, "format": "csv"},
    )
    assert resp.status_code == 200, resp.text
    text = resp.content.decode("utf-8-sig")
    lines = [line for line in text.splitlines() if line]
    assert lines[0].split(",") == [
        "File_ID",
        "FileName",
        "Date",
        "Machine_Name",
        "Machine_Type",
        "Machine_Serial",
        "Archive",
    ]
    assert len(lines) == 1 + 3  # три файла KH7700

    # XLSX - zip-подпись PK
    resp = client.post(
        f"/api/measure-files/{conn_id}/export",
        json={"machine_type": "KH7700", "include_rows": False, "format": "xlsx"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith(
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    assert resp.content[:2] == b"PK"


def test_unsupported_connection_kind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "service.db"))
    monkeypatch.setenv("MONITOR_ENABLED", "false")
    get_settings.cache_clear()
    try:
        app = create_app()
        with TestClient(app) as client:
            resp = client.post(
                "/api/connections",
                json={
                    "name": "source-dbf",
                    "kind": "dbf",
                    "params": {"file_path": str(tmp_path / "source.dbf")},
                },
            )
            assert resp.status_code == 201, resp.text
            conn_id = resp.json()["id"]
            resp = client.get(f"/api/measure-files/{conn_id}/machines")
            assert resp.status_code == 400
            assert resp.json()["error"]["code"] == "measure_files_kind_unsupported"
    finally:
        get_settings.cache_clear()
