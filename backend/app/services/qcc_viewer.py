"""Просмотр файлов контроля качества QCC (.qcc): Настройки и Спецификации.

QCC - файл контроля качества кристаллов установок типа PK408 (SARK/PiezoKid):
файл является базой Microsoft Access (Jet 4) с нестандартным расширением .qcc
(поддерживается mdb-адаптером как Access, Этап 16). Чтение - теми же
бэкендами, что и у .mdb: pyodbc (Windows) / mdbtools (Linux) / чистый
Python access-parser, выбор бэкенда автоматический.

Внутри файла - таблицы (по образцу PK408-33418.0Ka.qcc, программа v21.0,
формат RevID 105, версия 2.63):

- ``Setup`` - НАСТРОЙКИ: одна строка на ~250 колонок (опорная частота,
  сопротивление, мощность, паразитные резонансы 1-4, ДЛД шаги 1-35,
  единицы измерения, график, поиск и т.д.);
- ``Tests`` - СПЕЦИФИКАЦИИ: по строке на тип измерения (FR, C1, Q,
  NSPUR, NSPRR, NSPFR, SPUR, SPRR, SPFR, RR): пределы, опорные значения,
  режимы CL/бинов, формат вывода;
- ``Data`` - строки измерений, ``Statistics`` - статистика по типам,
  ``Groups``/``General Storage``/``Printouts``/``Version`` - служебные.

Форма просмотра - «в форме таблицы настроек и спецификации»:

- Настройки: одна строка Setup слишком широкая (250 колонок) - таблица
  разворачивается в колонки «Параметр | Значение» (вертикально) с делением
  на разделы: Основные, Паразитные резонансы (режимы 1-4), ДЛД (общие и
  шаги 1-35). Числовое «не задано» (пустое значение QCC >= 1e30, как DEF
  Saunders) показывается прочерком;
- Спецификации: таблица Tests как есть (строка = тип измерения) с
  русскими подписями колонок; расшифровка кодов типов измерений -
  MEASUREMENT_TYPE_LABELS.

Источник файла - путь на сервере (выбор через обозреватель), загрузка с
компьютера (upload, каталог data/uploads/qcc) или подключение mdb, чей
file_path указывает на .qcc (файлы, загруженные через «Файлы (.dbf/.mdb)»).
"""

from __future__ import annotations

import re
import shutil
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from time import monotonic
from typing import Any, BinaryIO

from app.core.config import get_settings
from app.core.errors import AppError
from app.db.adapters.base import ConnectionAdapter
from app.db.adapters.mdb_adapter import MdbAdapter
from app.services.tables import json_safe

# Расширение и подкаталог загрузок просмотрщика
QCC_EXTENSION = ".qcc"
QCC_UPLOAD_SUBDIR = "qcc"

# Имена таблиц QCC по роли (без учета регистра; первое существующее)
QCC_SETTINGS_TABLES: tuple[str, ...] = ("Setup",)
QCC_SPEC_TABLES: tuple[str, ...] = ("Tests",)
QCC_VERSION_TABLES: tuple[str, ...] = ("Version",)

# «Пустое» числовое значение QCC - как DEF Saunders в file_sources
EMPTY_THRESHOLD = 1e30

# Предел выгрузки списка загруженных файлов
MAX_LIST_FILES = 200


# ---------------------------------------------------------------------------
# Словари подписей: настройки (Setup), спецификации (Tests), типы измерений
# ---------------------------------------------------------------------------

# Подписи разовых колонок Setup (все прочие генерируются по шаблонам ниже)
SETUP_LABELS: dict[str, str] = {
    "setupid": "№ настроек",
    "programversion": "Версия программы",
    "referencefrequency": "Опорная частота, Гц",
    "resistance": "Сопротивление, Ом",
    "power": "Мощность возбуждения",
    "physicalload": "Физическая нагрузка",
    "referencecl": "Опорная CL",
    "originationdate": "Дата создания",
    "modificationdate": "Дата изменения",
    "alternatec0frequency": "Альтернативная частота C0, Гц",
    "averages": "Усреднений",
    "grapha": "График A",
    "graphb": "График B",
    "graphc": "График C",
    "searchdelay": "Поиск: задержка",
    "searchsweeprange": "Поиск: диапазон свипа",
    "searchsweepstart": "Поиск: свип от",
    "searchsweepstop": "Поиск: свип до",
    "searchstepsize": "Поиск: шаг",
    "boardnumber": "Номер платы",
    "measurefrovertemp": "Частота резонанса по температуре",
    "clisused": "CL используется",
    "fphysicalresistance": "Физическое сопротивление, Ом",
    "fdeltaf": "ΔF, Гц",
    "fstabilitycurvefittemperaturerangelowlimit": "Аппроксимация стабильности: нижний предел, °C",
    "fstabilitycurvefittemperaturerangehighlimit": "Аппроксимация стабильности: верхний предел, °C",
    "nstabilitycurvefitorder": "Порядок аппроксимации стабильности",
    "ftypicall": "Типовая L",
    "latleastaccess2002": "Формат не старше Access 2002",
    "filename": "Имя файла",
    "basepowerunit": "Ед. изм. базовой мощности",
    "description": "Описание",
    "originator": "Автор",
    "modifier": "Изменил",
    "modification": "Изменение",
    "loadtype": "Тип нагрузки",
    "sweeptype": "Тип свипа",
    "dldresistance": "Сопротивление ДЛД, Ом",
    "dldresistancemode": "Режим сопротивления ДЛД",
    "dlddelays": "Задержки ДЛД",
    "dldaverages": "Усреднений ДЛД",
    "spursweepextrasettings": "Доп. настройки свипа паразитных",
    "strgraphcustomizationsettings0": "Настройки графика 0",
    "strgraphcustomizationsettings1": "Настройки графика 1",
    "strgraphcustomizationsettings2": "Настройки графика 2",
    "strportfrequencyoffsets": "Смещения частот PORT",
    "strstabilitycurvefittemperaturerangeoption": "Опция диапазона температур аппроксимации",
}

# Подписи режимов паразитных резонансов (SpurN) по колонке
SPUR_PARAM_LABELS: dict[str, str] = {
    "resistance": "Сопротивление, Ом",
    "power": "Мощность возбуждения",
    "sweepstart": "Свип от",
    "sweepstop": "Свип до",
    "sweepsteps": "Точек свипа",
    "powerunit": "Ед. изм. мощности",
    "sweepunit": "Ед. изм. свипа",
}

# Подписи шагов ДЛД (DLDN) по колонке
DLD_PARAM_LABELS: dict[str, str] = {
    "beginpower": "Мощность от",
    "endpower": "Мощность до",
    "steps": "Число шагов",
    "beginpowerunit": "Ед. изм. (мощность от)",
    "endpowerunit": "Ед. изм. (мощность до)",
}

# Подписи всех колонок таблицы спецификаций Tests
TEST_LABELS: dict[str, str] = {
    "testsid": "№",
    "measurementtype": "Тип измерения",
    "label": "Метка",
    "unit": "Ед. изм.",
    "highlimit": "Верхний предел",
    "lowlimit": "Нижний предел",
    "referencevalue": "Опорное значение",
    "cl1": "CL1",
    "cl2": "CL2",
    "divisor": "Делитель",
    "fieldwidth": "Ширина поля",
    "decimalplaces": "Знаков после запятой",
    "showonprintout": "Показывать в отчёте",
    "bin": "Бин",
    "binmode": "Режим бинов",
    "testtypeid": "ID типа",
    "spursweep": "Свип паразитных",
    "nspurnumber": "№ паразитного режима",
    "lowtemperature": "Нижняя температура",
    "hightemperature": "Верхняя температура",
    "stepnumber": "Номер шага",
    "inflectiontemperature": "Точка перегиба, °C",
    "curvefittemperature": "Температура аппроксимации",
    "fsensitivity": "Чувствительность",
    "nreferencetemperatureoccurrence": "Вхождение опорной температуры",
    "freferencetemperature": "Опорная температура",
    "fhidrivedbm": "Высокое возбуждение, дБм",
    "fhidrivesoak": "Выдержка высокого возбуждения",
    "ndldrangemode": "Режим диапазона ДЛД",
    "nmindldstep": "Мин. шаг ДЛД",
    "nmaxdldstep": "Макс. шаг ДЛД",
    "fhidrivedutycycle": "Скважность высокого возбуждения",
    "ncurvefit": "Аппроксимация (полином)",
    "naverages": "Усреднений",
    "ftesttypeoffset": "Смещение типа измерения",
    "fdeltatemperature": "Δ температуры",
    "referencemode": "Режим опорного значения",
    "clmode": "Режим CL",
    "strcl2mode": "Режим CL2",
    "strparameters": "Параметры",
    "strtemperaturerangeoption": "Опция диапазона температур",
    "strfiltergroupsettings": "Настройки группы фильтров",
}

# Расшифровка кодов типов измерений (колонка MeasurementType)
MEASUREMENT_TYPE_LABELS: dict[str, str] = {
    "FR": "Частота резонанса",
    "C1": "Ёмкость C1",
    "Q": "Добротность",
    "RR": "Сопротивление резонатора",
    "NSPUR": "Паразитные: сопротивление",
    "NSPRR": "Паразитные: сопротивление, относительное",
    "NSPFR": "Паразитные: частота",
    "SPUR": "Паразитные: уровень",
    "SPRR": "Паразитные: уровень, относительный",
    "SPFR": "Паразитные: частота уровня",
}

# Логические колонки Access (Да=-1 / Нет=0)
BOOL_COLUMNS: frozenset[str] = frozenset(
    {
        "showonprintout",
        "clisused",
        "latleastaccess2002",
        "measurefrovertemp",
        "nuseoriginalmaxheaterhighdrivesoak",
    }
)

# Шаблоны разделов настроек: (regex, генератор раздела и подписи)
_SPUR_RE = re.compile(
    r"^Spur(?P<param>Resistance|Power|SweepStart|SweepStop|SweepSteps|PowerUnit|SweepUnit)(?P<num>\d+)$",
    re.IGNORECASE,
)
_DLD_RE = re.compile(
    r"^DLD(?P<param>BeginPower|EndPower|Steps|BeginPowerUnit|EndPowerUnit)(?P<num>\d+)$",
    re.IGNORECASE,
)
_DLD_COMMON = frozenset(
    {
        "dldresistance",
        "dldresistancemode",
        "dlddelays",
        "dldaverages",
    }
)


def _section_key_for(column: str) -> tuple[str, str, str]:
    """Ключ раздела, заголовок и подпись для колонки Setup.

    Возвращает (section_key, section_title, label). Числовые семейства
    (паразитные резонансы 1-4, ДЛД шаги 1-35) получают собственные разделы
    «режим N»/«шаг N», чтобы каждый блок был виден отдельно.
    """
    folded = column.strip().casefold()

    spur = _SPUR_RE.match(column.strip())
    if spur:
        num = int(spur.group("num"))
        param = spur.group("param").casefold()
        label = SPUR_PARAM_LABELS.get(param, param)
        return (f"spur-{num}", f"Паразитные резонансы — режим {num}", f"Режим {num}: {label}")

    dld = _DLD_RE.match(column.strip())
    if dld:
        num = int(dld.group("num"))
        param = dld.group("param").casefold()
        label = DLD_PARAM_LABELS.get(param, param)
        return (f"dld-{num}", f"ДЛД — шаг {num}", f"Шаг {num}: {label}")

    if folded in _DLD_COMMON:
        label = SETUP_LABELS.get(folded, column)
        return ("dld-common", "ДЛД — общие", label)

    if folded == "spursweepextrasettings":
        return ("spur-common", "Паразитные резонансы — общие", SETUP_LABELS[folded])

    label = SETUP_LABELS.get(folded)
    if label:
        return ("main", "Основные", label)
    return ("main", "Основные", column)


def _test_label(column: str) -> str:
    """Подпись колонки таблицы спецификаций (Tests)."""
    folded = column.strip().casefold()
    return TEST_LABELS.get(folded, column)


# ---------------------------------------------------------------------------
# Форматирование значений
# ---------------------------------------------------------------------------


def is_empty_value(value: Any) -> bool:
    """True для пустого значения QCC: None или |число| >= 1e30."""
    if value is None:
        return True
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return abs(float(value)) >= EMPTY_THRESHOLD
        except (TypeError, ValueError, OverflowError):
            return False
    return False


def format_value(value: Any, *, boolean: bool = False) -> str:
    """Значение для отображения в таблице настроек/спецификаций.

    - пустое QCC (None / >=1e30) - прочерк «—»;
    - логические колонки - Да/Нет (-1/0 в Access);
    - целые числа без дробной части - без «.0»;
    - дата-время - «ГГГГ-ММ-ДД ЧЧ:ММ:СС»;
    - байты - hex-строка; остальное - как есть (строки без рамок).
    """
    if is_empty_value(value):
        return "—"
    if value is None:
        return "—"
    if boolean and isinstance(value, (int, float)) and not isinstance(value, bool):
        if int(value) == -1:
            return "Да"
        if int(value) == 0:
            return "Нет"
        return str(value)
    if isinstance(value, bool):
        return "Да" if value else "Нет"
    if isinstance(value, (datetime, date)):
        text = value.isoformat(sep=" ")
        return text.split(".")[0]
    if isinstance(value, float):
        if value.is_integer():
            return str(int(value))
        return repr(value)
    if isinstance(value, bytes):
        return value.hex()
    if isinstance(value, str):
        trimmed = value.strip()
        return trimmed if trimmed else "—"
    return str(value)


# ---------------------------------------------------------------------------
# Открытие QCC и чтение таблиц
# ---------------------------------------------------------------------------


@contextmanager
def open_qcc(path: Path) -> Iterator[MdbAdapter]:
    """Открывает файл .qcc адаптером Access (без записи в БД подключений).

    Бэкенд выбирается автоматически: pyodbc (Windows) -> mdbtools (Linux) ->
    чистый Python access-parser. Путь проверяется: существующий файл .qcc.
    """
    clean = Path(path)
    if clean.suffix.lower() != QCC_EXTENSION:
        raise AppError(
            code="qcc_invalid_extension",
            message=f"Ожидается файл {QCC_EXTENSION}, получен '{clean.suffix or 'без расширения'}'",
            http_status=400,
        )
    if not clean.exists() or not clean.is_file():
        raise AppError(
            code="qcc_file_not_found",
            message=f"Файл QCC не найден: {clean}",
            http_status=404,
        )
    adapter = MdbAdapter(_qcc_config(clean))
    try:
        adapter.connect()
        yield adapter
    finally:
        try:
            adapter.close()
        except Exception:  # noqa: BLE001 - закрытие не должно ломать просмотр
            pass


def _qcc_config(path: Path):
    """ConnectionConfig для одного файла .qcc (только чтение)."""
    from app.db.adapters.base import ConnectionConfig

    return ConnectionConfig(
        kind="mdb",
        file_path=str(path),
        params={"file_path": str(path)},
        read_only=True,
    )


def _resolve_qcc_table(
    adapter: ConnectionAdapter,
    candidates: tuple[str, ...],
) -> str | None:
    """Каноническое имя таблицы QCC по списку кандидатов (без регистра)."""
    try:
        listed = adapter.list_tables()
    except Exception:  # noqa: BLE001 - у файловых источников своя ошибка
        return None
    folded_names = {
        item.name.casefold(): item.name
        for item in listed
        if (item.table_type or "table") == "table"
    }
    for candidate in candidates:
        found = folded_names.get(candidate.strip().casefold())
        if found:
            return found
    return None


def _read_table(adapter: ConnectionAdapter, table: str) -> tuple[list[str], list[dict[str, Any]]]:
    """Читает таблицу QCC целиком: (колонки в порядке файла, строки-словари)."""
    headers, rows = adapter.read_table_data(table)
    result: list[dict[str, Any]] = []
    for row in rows:
        result.append(
            {
                name: json_safe(row[idx] if idx < len(row) else None)
                for idx, name in enumerate(headers)
            }
        )
    return headers, result


# ---------------------------------------------------------------------------
# Сборка представления: настройки + спецификации
# ---------------------------------------------------------------------------


def build_qcc_view(
    adapter: ConnectionAdapter, *, path: Path, display_name: str | None = None
) -> dict[str, Any]:
    """Строит представление файла QCC: сводка, настройки, спецификации.

    display_name - исходное имя пользователя (для загруженных файлов, у
    которых имя на сервере дополнено уникальным суффиксом).
    """
    started = monotonic()

    tables_summary = _tables_summary(adapter)
    settings_block = _settings_block(adapter)
    specs_block = _specs_block(adapter)
    version_block = _version_block(adapter)

    stat = path.stat()
    view = {
        "file": {
            "path": str(path),
            "name": display_name or path.name,
            "size_bytes": stat.st_size,
            "size_mb": round(stat.st_size / (1024 * 1024), 3),
            "modified": datetime.fromtimestamp(stat.st_mtime).isoformat(sep=" "),
            "source": "server",
        },
        "format": {
            "backend": str(getattr(adapter, "backend", "")),
            **version_block,
        },
        "tables": tables_summary,
        "settings": settings_block,
        "specifications": specs_block,
        "duration_ms": int((monotonic() - started) * 1000),
    }
    return view


def _tables_summary(adapter: ConnectionAdapter) -> list[dict[str, Any]]:
    """Сводка по всем таблицам файла: имя, строки, колонки."""
    summary: list[dict[str, Any]] = []
    try:
        listed = adapter.list_tables()
    except Exception:  # noqa: BLE001
        return summary
    for item in listed:
        if (item.table_type or "table") != "table":
            continue
        rows = 0
        columns: list[str] = []
        try:
            columns, table_rows = _read_table(adapter, item.name)
            rows = len(table_rows)
        except Exception:  # noqa: BLE001 - служебные таблицы могут не читаться
            try:
                columns = [c.name for c in adapter.list_columns(item.name)]
            except Exception:  # noqa: BLE001
                columns = []
        summary.append(
            {
                "name": item.name,
                "rows": rows,
                "columns": len(columns),
            }
        )
    return summary


def _settings_block(adapter: ConnectionAdapter) -> dict[str, Any]:
    """Таблица Setup в форме «Параметр | Значение» с разделами."""
    table = _resolve_qcc_table(adapter, QCC_SETTINGS_TABLES)
    if table is None:
        return {
            "table": None,
            "note": "В файле нет таблицы настроек (Setup)",
            "total": 0,
            "sections": [],
        }

    columns, rows = _read_table(adapter, table)
    row = rows[0] if rows else {}

    sections: list[dict[str, Any]] = []
    section_index: dict[str, dict[str, Any]] = {}
    for name in columns:
        section_key, section_title, label = _section_key_for(name)
        section = section_index.get(section_key)
        if section is None:
            section = {"key": section_key, "title": section_title, "items": []}
            section_index[section_key] = section
            sections.append(section)
        raw = row.get(name)
        boolean = name.strip().casefold() in BOOL_COLUMNS
        section["items"].append(
            {
                "parameter": name,
                "label": label,
                "value": raw,
                "display": format_value(raw, boolean=boolean),
                "boolean": boolean,
            }
        )

    # Порядок разделов: Основные, паразитные общие, режимы 1-4, ДЛД общие, шаги 1-35
    def _order(section: dict[str, Any]) -> tuple[int, int]:
        key = section["key"]
        if key == "main":
            return (0, 0)
        if key == "spur-common":
            return (1, 0)
        if key.startswith("spur-"):
            return (2, int(key.split("-")[1]))
        if key == "dld-common":
            return (3, 0)
        if key.startswith("dld-"):
            return (4, int(key.split("-")[1]))
        return (9, 0)

    sections.sort(key=_order)
    total = sum(len(section["items"]) for section in sections)
    return {
        "table": table,
        "total": total,
        "rows_in_file": len(rows),
        "sections": sections,
        "note": None if rows else "Таблица Setup пуста",
    }


def _specs_block(adapter: ConnectionAdapter) -> dict[str, Any]:
    """Таблица Tests (спецификации) с подписями колонок."""
    table = _resolve_qcc_table(adapter, QCC_SPEC_TABLES)
    if table is None:
        return {
            "table": None,
            "note": "В файле нет таблицы спецификаций (Tests)",
            "columns": [],
            "rows": [],
            "measurement_type_labels": {},
        }

    columns, rows = _read_table(adapter, table)
    type_labels = {
        str(row.get("MeasurementType")).strip(): MEASUREMENT_TYPE_LABELS.get(
            str(row.get("MeasurementType")).strip(),
            str(row.get("MeasurementType")).strip(),
        )
        for row in rows
        if row.get("MeasurementType")
    }
    return {
        "table": table,
        "note": None if rows else "Таблица Tests пуста",
        "columns": [
            {
                "name": name,
                "label": _test_label(name),
                "boolean": name.strip().casefold() in BOOL_COLUMNS,
            }
            for name in columns
        ],
        "rows": rows,
        "measurement_type_labels": type_labels,
    }


def _version_block(adapter: ConnectionAdapter) -> dict[str, Any]:
    """Таблица Version: версия формата и Revision."""
    table = _resolve_qcc_table(adapter, QCC_VERSION_TABLES)
    if table is None:
        return {"revision": None, "rev_id": None}
    _columns, rows = _read_table(adapter, table)
    row = rows[0] if rows else {}
    return {
        "revision": row.get("Version"),
        "rev_id": row.get("RevID"),
    }


def view_qcc_file(path: Path, *, display_name: str | None = None) -> dict[str, Any]:
    """Просмотр файла QCC по пути на сервере."""
    with open_qcc(Path(path)) as adapter:
        return build_qcc_view(adapter, path=Path(path), display_name=display_name)


def view_qcc_connection(adapter: ConnectionAdapter, *, file_path: Path) -> dict[str, Any]:
    """Просмотр QCC через адаптер существующего подключения mdb."""
    view = build_qcc_view(adapter, path=file_path)
    view["file"]["source"] = "connection"
    return view


# ---------------------------------------------------------------------------
# Загрузка QCC с компьютера и список загруженных
# ---------------------------------------------------------------------------


def qcc_upload_dir() -> Path:
    """Каталог загрузок просмотрщика: <upload_dir>/qcc."""
    root = get_settings().upload_dir
    target = root / QCC_UPLOAD_SUBDIR
    target.mkdir(parents=True, exist_ok=True)
    return target


def qcc_upload_limits() -> dict[str, Any]:
    """Лимиты загрузки QCC и свободное место (общие с загрузкой Access)."""
    settings = get_settings()
    target = qcc_upload_dir()
    free_bytes = shutil.disk_usage(target).free
    return {
        "upload_dir": str(target),
        "max_upload_mb": settings.mdb_max_upload_mb,
        "min_free_space_mb": settings.mdb_min_free_space_mb,
        "free_space_mb": round(free_bytes / (1024 * 1024), 2),
        "allowed_extensions": [QCC_EXTENSION],
    }


_CHUNK_SIZE = 1024 * 1024  # 1 MiB


def save_qcc_upload(
    *,
    filename: str,
    stream: BinaryIO,
    content_length: int | None = None,
) -> dict[str, Any]:
    """Сохраняет загруженный .qcc в каталог загрузок просмотрщика.

    В отличие от загрузки Access на странице «Файлы» НЕ создает подключение:
    файл кладется в data/uploads/qcc и открывается просмотрщиком по пути.
    Лимиты размера и свободного места - общие с загрузкой .mdb (Этап 16).
    """
    started = monotonic()
    settings = get_settings()
    orig_name = Path(filename or "file.qcc").name
    if Path(orig_name).suffix.lower() != QCC_EXTENSION:
        raise AppError(
            code="qcc_invalid_extension",
            message=f"Ожидается файл {QCC_EXTENSION}, получен '{Path(orig_name).suffix or 'без расширения'}'",
            http_status=400,
        )

    target_dir = qcc_upload_dir()
    max_bytes = max(1, settings.mdb_max_upload_mb) * 1024 * 1024
    min_free_bytes = max(0, settings.mdb_min_free_space_mb) * 1024 * 1024
    if content_length is not None and content_length > max_bytes:
        raise AppError(
            code="file_too_large",
            message=f"Размер файла превышает лимит {settings.mdb_max_upload_mb} МБ",
            http_status=413,
            details={"max_upload_mb": settings.mdb_max_upload_mb, "size_bytes": content_length},
        )

    free_before = shutil.disk_usage(target_dir).free
    if free_before < min_free_bytes:
        raise AppError(
            code="insufficient_disk_space",
            message=(
                f"Недостаточно свободного места на диске "
                f"(требуется резерв минимум {settings.mdb_min_free_space_mb} МБ)"
            ),
            http_status=507,
            details={
                "free_bytes": free_before,
                "min_free_space_mb": settings.mdb_min_free_space_mb,
            },
        )

    safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(orig_name).stem).strip("._") or "qcc"
    final_path = target_dir / f"{safe_stem}_{uuid.uuid4().hex[:8]}{QCC_EXTENSION}"
    temp_path = target_dir / f".tmp_{final_path.name}"

    written = 0
    try:
        with temp_path.open("wb") as out:
            while True:
                chunk = stream.read(_CHUNK_SIZE)
                if not chunk:
                    break
                written += len(chunk)
                if written > max_bytes:
                    raise AppError(
                        code="file_too_large",
                        message=f"Размер файла превышает лимит {settings.mdb_max_upload_mb} МБ",
                        http_status=413,
                        details={
                            "max_upload_mb": settings.mdb_max_upload_mb,
                            "size_bytes": written,
                        },
                    )
                out.write(chunk)
        if written == 0:
            raise AppError(
                code="empty_upload",
                message="Загруженный файл QCC пуст",
                http_status=400,
            )
        free_after = shutil.disk_usage(target_dir).free
        if free_after < min_free_bytes:
            raise AppError(
                code="insufficient_disk_space",
                message=(
                    "Недостаточно свободного места на диске после записи "
                    f"(резерв {settings.mdb_min_free_space_mb} МБ)"
                ),
                http_status=507,
                details={
                    "free_bytes": free_after,
                    "min_free_space_mb": settings.mdb_min_free_space_mb,
                },
            )
        temp_path.replace(final_path)
    except Exception:
        temp_path.unlink(missing_ok=True)
        final_path.unlink(missing_ok=True)
        raise

    return {
        "filename": orig_name,
        "path": str(final_path),
        "size_bytes": written,
        "duration_ms": int((monotonic() - started) * 1000),
    }


def list_qcc_uploads() -> list[dict[str, Any]]:
    """Загруженные через просмотрщик .qcc и .qcc, загруженные как Access.

    Оба каталога (upload_dir и upload_dir/qcc) сканируются плоско; список
    сортируется по времени изменения (новые первыми), лимит MAX_LIST_FILES.
    """
    root = get_settings().upload_dir
    candidates: list[Path] = []
    for directory in (root, qcc_upload_dir()):
        try:
            candidates.extend(
                entry
                for entry in directory.iterdir()
                if entry.is_file() and entry.suffix.lower() == QCC_EXTENSION
            )
        except OSError:
            continue
    unique = {str(p): p for p in candidates}
    files = sorted(unique.values(), key=lambda p: p.stat().st_mtime, reverse=True)[:MAX_LIST_FILES]
    return [
        {
            "path": str(item),
            "name": item.name,
            "size_bytes": item.stat().st_size,
            "modified": datetime.fromtimestamp(item.stat().st_mtime).isoformat(sep=" "),
        }
        for item in files
    ]


__all__ = [
    "QCC_EXTENSION",
    "EMPTY_THRESHOLD",
    "MEASUREMENT_TYPE_LABELS",
    "build_qcc_view",
    "format_value",
    "is_empty_value",
    "list_qcc_uploads",
    "open_qcc",
    "qcc_upload_dir",
    "qcc_upload_limits",
    "save_qcc_upload",
    "view_qcc_connection",
    "view_qcc_file",
]
