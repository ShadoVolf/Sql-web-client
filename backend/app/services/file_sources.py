"""Просмотр содержимого файловых источников измерений: MDB / MDT / DBF (Этап 21).

Вкладка «Файлы просмотр»: содержимое файлов, подключенных как источники
(kind='mdb' | 'dbf'), выводится в удобном для оператора виде по типу файла
(как рабочая обработка DashBoard_New/Temperature_Measure, ветка
Main_current_work):

- ``.mdb`` - файлы данных W2200 (Saunders): таблица Crystal Data -
  позиции strCrystalID, температура fSetTemperature, частота fFrequencyPPM
  (ppm от опорной fReferenceFrequency Post Process Data), сопротивление
  fRr, C0 fC0, C1 fC1, L fL; Rsp1/Frsp1 - ослабление нежелательных
  резонансов и его частота (Make_Measure.add_spur / Report._TU_PARAMS);
- ``.mdt`` - файлы данных TTS100 (Transat, аналог dBase IV): позиции
  RINGPOS, температура SETPOINT, частота F0_MHZ/FL_MHZ, R R_OHMS, Q Q_K,
  C0 C0_PF, C1 C1_FF, L L1_MH (Analyze_Data.get_file_inf_TTS100);
- ``.dbf`` - файлы данных KH7700: позиции XTALROW, температура TEMP,
  частота FS/FL, R RS, Q Q, C0 C0, C1 C1, L L
  (Analyze_Data.get_file_inf_KH7700, Make_Measure.table_config).

Данные читаются адаптерами dbf/mdb через пул подключений проекта: единый
SELECT * FROM <таблица> в SQLite-зеркало адаптера и разбор строк в памяти
по правилам Temperature_Measure. Основные параметры выводятся колонками
«Позиции | Temp | Freq (F) | R | Q | C0 | C1 | L | Rsp1 | Frsp1».
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any

from app.core.errors import AppError
from app.db.adapters.base import ConnectionAdapter
from app.services.tables import json_safe

# Файловые типы подключения, поддерживаемые вкладкой
FILE_SOURCE_KINDS: tuple[str, ...] = ("dbf", "mdb")

# Ключи типа файла: расширение файла источника (dbf-адаптер держит .dbf/.mdt)
FILE_TYPE_KEYS: dict[str, str] = {
    "mdt": "tts100",
    "dbf": "kh7700",
    "mdb": "w2200",
    "accdb": "w2200",
    "qcc": "w2200",
    "run": "w2200",
}

# Человекочитаемые подписи типов
FILE_TYPE_LABELS: dict[str, str] = {
    "tts100": "TTS100 (файлы данных Transat, .mdt)",
    "kh7700": "KH7700 (файлы данных KH7700, .dbf)",
    "w2200": "W2200 (файлы данных Saunders, .mdb)",
}


def ensure_file_source_kind(kind: str) -> None:
    """Проверяет, что подключение - файловый источник MDB/MDT/DBF."""
    if kind not in FILE_SOURCE_KINDS:
        raise AppError(
            code="file_sources_kind_unsupported",
            message=(
                "Просмотр файлов измерений поддерживает файловые типы "
                f"{', '.join(FILE_SOURCE_KINDS)}; получен {kind}"
            ),
            http_status=400,
        )


def file_type_label(file_type: str) -> str:
    return FILE_TYPE_LABELS.get(file_type, file_type)


def _to_float(value: Any) -> float | None:
    """Приводит значение к float; пусто/мусор Saunders 1e+30 -> None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    # Saunders-пустое значение (DEF) - не показывать как результат
    if number >= 1e30 or number <= -1e30:
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _position_norm(value: Any) -> str:
    """Нормализует позицию: обрезает пробелы, убирает ведущие нули (A001->A1)."""
    text = str(value or "").strip()
    match = re.match(r"^([A-Za-z]+)0*(\d+)$", text)
    if match:
        return f"{match.group(1).upper()}{int(match.group(2))}"
    return text


def _position_sort_key(position: str) -> tuple[str, int]:
    """Ключ сортировки позиций: буква по алфавиту, номер по возрастанию."""
    match = re.match(r"^([A-Za-z]+)(\d+)$", position)
    if match:
        return (match.group(1).upper(), int(match.group(2)))
    return (position, 0)


# ---------------------------------------------------------------------------
# Каркас результата: основные параметры файла измерений
# ---------------------------------------------------------------------------

# Колонки основных параметров как в таблице Temperature_Measure
MAIN_COLUMNS: tuple[str, ...] = (
    "Позиции",
    "Temp",
    "Freq (F)",
    "R",
    "Q",
    "C0",
    "C1",
    "L",
    "Rsp1",
    "Frsp1",
)


@dataclass(slots=True)
class SourceRow:
    """Строка исходных данных файла: позиция + измеренные параметры."""

    position: str
    temp: float | None
    freq: float | None
    r: float | None
    q: float | None
    c0: float | None
    c1: float | None
    l: float | None  # noqa: E741 - поле API (индуктивность L)
    rsp1: float | None = None
    frsp1: float | None = None
    extra: dict[str, float | None] | None = None


def _pick_col(columns: list[str], *candidates: str) -> str | None:
    """Первое существующее имя колонки (без учета регистра)."""
    folded = {name.casefold(): name for name in columns}
    for want in candidates:
        canonical = folded.get(want.casefold())
        if canonical:
            return canonical
    return None


def _pick_cols_pattern(columns: list[str], pattern: str) -> list[str]:
    """Все колонки, подходящие под шаблон, в порядке файла (напр. SSCAN_FS*)."""
    regex = re.compile(pattern, re.IGNORECASE)
    return [name for name in columns if regex.fullmatch(name)]


def _has_any_nonzero(rows: list[dict[str, Any]], col: str) -> bool:
    """Есть ли в строках ненулевое числовое значение колонки."""
    for row in rows:
        if (_to_float(row.get(col)) or 0.0) != 0.0:
            return True
    return False


def _rows_as_dicts(rows: list[list[Any]], columns: list[str]) -> list[dict[str, Any]]:
    """Строки результата SELECT -> список словарей по именам колонок."""
    result: list[dict[str, Any]] = []
    for row in rows:
        result.append(
            {name: row[idx] if idx < len(row) else None for idx, name in enumerate(columns)}
        )
    return result


# ---------------------------------------------------------------------------
# TTS100 (.mdt): F0_MHZ / FL_MHZ, Q_K, R_OHMS, C0_PF, C1_FF, L1_MH
# ---------------------------------------------------------------------------

# Условные колонки MDT (TTS100): частота в нагрузке FL_MHZ и F0L_MHZ,
# выводятся только если хотя бы в части строк значение отлично от 0
TTS100_EXTRA_COLS: tuple[str, ...] = ("F0L_MHZ", "FL_MHZ")


def tts100_extra_columns(rows: list[dict[str, Any]], columns: list[str]) -> list[str]:
    """Условные колонки TTS100: F0L_MHZ/FL_MHZ с ненулевыми значениями."""
    result: list[str] = []
    for want in TTS100_EXTRA_COLS:
        col = _pick_col(columns, want)
        if col and _has_any_nonzero(rows, col):
            result.append(col)
    return result


def parse_tts100_rows(
    rows: list[dict[str, Any]],
    columns: list[str],
    extra_cols: list[str] | None = None,
) -> list[SourceRow]:
    """Разбор строк Transat (TTS100) - как get_file_inf_TTS100.

    Позиция = RINGPOS (кольцо RINGID опционально суффиксом), температура
    SETPOINT, частота F0_MHZ (или FL_MHZ в нагрузке), параметры резонатора
    R_OHMS/Q_K/C0_PF/C1_FF/L1_MH. extra_cols - условные колонки файла
    (F0L_MHZ/FL_MHZ), значения копируются в extra строки.
    """
    pos_col = _pick_col(columns, "RINGPOS", "position")
    ring_col = _pick_col(columns, "RINGID", "ring")
    temp_col = _pick_col(columns, "SETPOINT", "TEMP")
    fs_col = _pick_col(columns, "F0_MHZ", "FS", "F0L_MHZ")
    fl_col = _pick_col(columns, "FL_MHZ", "F0L_MHZ", "FL")
    r_col = _pick_col(columns, "R_OHMS", "R", "RR")
    q_col = _pick_col(columns, "Q_K", "Q", "Qfactor")
    c0_col = _pick_col(columns, "C0_PF", "C0", "C0M_PF")
    c1_col = _pick_col(columns, "C1_FF", "C1", "C1M_PF")
    l_col = _pick_col(columns, "L1_MH", "L", "Ls")
    extra_cols = extra_cols or []

    parsed: list[SourceRow] = []
    for row in rows:
        position = _position_norm(row.get(pos_col) if pos_col else None)
        if ring_col:
            ring = row.get(ring_col)
            if ring not in (None, "", 0, "0"):
                position = f"{ring}{position}" if str(ring).strip() not in ("", "0") else position
        temp = _to_float(row.get(temp_col) if temp_col else None)
        freq = _to_float(row.get(fs_col) if fs_col else None)
        if freq is None and fl_col:
            freq = _to_float(row.get(fl_col))
        elif freq is not None and fl_col:
            fl_val = _to_float(row.get(fl_col))
            # В нагрузке значима FL (Saunders(FR) -> SERIES): берем FL, если F0 нет
            if freq == 0.0 and fl_val not in (None, 0.0):
                freq = fl_val
        parsed.append(
            SourceRow(
                position=position,
                temp=temp,
                freq=freq,
                r=_to_float(row.get(r_col) if r_col else None),
                q=_to_float(row.get(q_col) if q_col else None),
                c0=_to_float(row.get(c0_col) if c0_col else None),
                c1=_to_float(row.get(c1_col) if c1_col else None),
                l=_to_float(row.get(l_col) if l_col else None),
                extra={col: _to_float(row.get(col)) for col in extra_cols},
            )
        )
    return parsed


# ---------------------------------------------------------------------------
# KH7700 (.dbf): XTALROW, TEMP, FS/FL, RS, C0, C1, Q, L + DLD_RS* (спуры)
# ---------------------------------------------------------------------------

# Шаблоны условных колонок DBF (KH7700): частота в нагрузке FL и все
# SSCAN_FS*/SSCAN_RS* (сканирование спуров), выводятся только если колонка
# существует и хотя бы в части строк значение отлично от 0
KH7700_EXTRA_PATTERNS: tuple[str, ...] = (
    r"FL",
    r"SSCAN_FS\d*",
    r"SSCAN_RS\d*",
)


def kh7700_extra_columns(rows: list[dict[str, Any]], columns: list[str]) -> list[str]:
    """Условные колонки KH7700: FL и SSCAN_FS*/SSCAN_RS* с ненулевыми значениями."""
    result: list[str] = []
    taken: set[str] = set()
    for pattern in KH7700_EXTRA_PATTERNS:
        for col in _pick_cols_pattern(columns, pattern):
            if col in taken:
                continue
            if _has_any_nonzero(rows, col):
                result.append(col)
                taken.add(col)
    return result


def parse_kh7700_rows(
    rows: list[dict[str, Any]],
    columns: list[str],
    extra_cols: list[str] | None = None,
) -> list[SourceRow]:
    """Разбор строк KH7700 - как get_file_inf_KH7700.

    Позиция XTALROW, температура TEMP, частота FS (FL в нагрузке),
    R RS, параметры C0/C1/Q/L. Rsp1/Frsp1 - спуры DLD_RS1/SSCAN_RS1:
    ослабление нежелательного резонанса считается от R основной
    моды (Make_Measure.add_spur): Rsp1 = -20*log10(R/SPUR_1), дБ.
    extra_cols - условные колонки файла (FL, SSCAN_FS*/SSCAN_RS*),
    значения копируются в extra строки.
    """
    pos_col = _pick_col(columns, "XTALROW", "POSITION")
    temp_col = _pick_col(columns, "TEMP")
    fs_col = _pick_col(columns, "FS", "Fs")
    fl_col = _pick_col(columns, "FL", "Fl")
    r_col = _pick_col(columns, "RS", "R", "RR")
    q_col = _pick_col(columns, "Q")
    c0_col = _pick_col(columns, "C0")
    c1_col = _pick_col(columns, "C1")
    l_col = _pick_col(columns, "L")
    # Спуры: DLD_RS* - сопротивление нежелательных резонансов; частота
    # спура ищется в DLD_FS* той же позиции
    spur_col = _pick_col(columns, "DLD_RS1", "SSCAN_RS1", "SPUR_1")
    spur_freq_col = _pick_col(columns, "DLD_FS1", "SSCAN_FS1", "SPFR_1")
    extra_cols = extra_cols or []

    parsed: list[SourceRow] = []
    for row in rows:
        r_val = _to_float(row.get(r_col) if r_col else None)
        freq = _to_float(row.get(fs_col) if fs_col else None)
        if freq in (None, 0.0) and fl_col:
            fl_val = _to_float(row.get(fl_col))
            if fl_val not in (None, 0.0):
                freq = fl_val
        rsp1 = None
        spur_val = _to_float(row.get(spur_col) if spur_col else None)
        if spur_val is not None and spur_val > 0 and r_val is not None and r_val > 0:
            # Ослабление нежелательного резонанса, дБ (Make_Measure.add_spur)
            rsp1 = -20.0 * math.log10(r_val / spur_val)
        parsed.append(
            SourceRow(
                position=_position_norm(row.get(pos_col) if pos_col else None),
                temp=_to_float(row.get(temp_col) if temp_col else None),
                freq=freq,
                r=r_val,
                q=_to_float(row.get(q_col) if q_col else None),
                c0=_to_float(row.get(c0_col) if c0_col else None),
                c1=_to_float(row.get(c1_col) if c1_col else None),
                l=_to_float(row.get(l_col) if l_col else None),
                rsp1=rsp1,
                frsp1=_to_float(row.get(spur_freq_col) if spur_freq_col else None),
                extra={col: _to_float(row.get(col)) for col in extra_cols},
            )
        )
    return parsed


# ---------------------------------------------------------------------------
# W2200 (.mdb): Crystal Data (Saunders)
# ---------------------------------------------------------------------------


def parse_w2200_rows(
    rows: list[dict[str, Any]], columns: list[str], reference_freq: float | None
) -> list[SourceRow]:
    """Разбор строк Saunders W2200 - как get_file_inf_W2200.

    Позиция strCrystalID, температура fSetTemperature, частота - ppm
    fFrequencyPPM от опорной частоты (fReferenceFrequency Post Process
    Data, для основного канала F = ppm*Fref/1e6), R fRr, C0 fC0, C1 fC1,
    L fL. Rsp1/Frsp1 для Saunders - параметры сетапа из Setup Data не
    измеряются, выводятся пустыми.
    """
    pos_col = _pick_col(columns, "strCrystalID")
    temp_col = _pick_col(columns, "fSetTemperature", "fActualTemperature")
    ppm_col = _pick_col(columns, "fFrequencyPPM")
    r_col = _pick_col(columns, "fRr", "fR")
    c0_col = _pick_col(columns, "fC0")
    c1_col = _pick_col(columns, "fC1")
    l_col = _pick_col(columns, "fL")

    parsed: list[SourceRow] = []
    for row in rows:
        ppm = _to_float(row.get(ppm_col) if ppm_col else None)
        freq = None
        if ppm is not None and reference_freq:
            # Частота кГц-номинал Saunders: F = ppm * Fref / 1e6
            freq = ppm * reference_freq / 1e6
        parsed.append(
            SourceRow(
                position=_position_norm(row.get(pos_col) if pos_col else None),
                temp=_to_float(row.get(temp_col) if temp_col else None),
                freq=freq,
                r=_to_float(row.get(r_col) if r_col else None),
                q=None,
                c0=_to_float(row.get(c0_col) if c0_col else None),
                c1=_to_float(row.get(c1_col) if c1_col else None),
                l=_to_float(row.get(l_col) if l_col else None),
            )
        )
    return parsed


# ---------------------------------------------------------------------------
# Сервис: выборка таблиц файла и разбор по типу
# ---------------------------------------------------------------------------


def _detect_file_type(adapter: ConnectionAdapter, params: dict[str, Any]) -> str | None:
    """Определяет тип файла измерений по расширению источника."""
    file_path = str(params.get("file_path") or params.get("folder_path") or "")
    for ext, file_type in FILE_TYPE_KEYS.items():
        if file_path.casefold().endswith(f".{ext}"):
            return file_type
    return None


def detect_file_type_by_columns(columns: list[str]) -> str | None:
    """Определяет тип файла измерений по сигнатуре колонок таблицы.

    Надежнее расширения: DBF-источник может быть подключен папкой со
    смешанными файлами (`.mdt` TTS100 + `.dbf` KH7700), и у самой таблицы
    расширения нет. Сигнатуры как в table_config Make_Measure:
    RINGPOS/F0_MHZ - TTS100, XTALROW/FS - KH7700, strCrystalID - W2200.
    """
    folded = {str(name).casefold() for name in columns}
    if "ringpos" in folded or "f0_mhz" in folded:
        return "tts100"
    if "xtalrow" in folded:
        return "kh7700"
    if "strcrystalid" in folded:
        return "w2200"
    return None


def detect_file_type(
    adapter: ConnectionAdapter, params: dict[str, Any], table: str | None = None
) -> str | None:
    """Тип файла измерений: расширение источника, иначе сигнатура колонок таблицы."""
    by_ext = _detect_file_type(adapter, params)
    if by_ext:
        return by_ext
    if table is None:
        return None
    try:
        columns = [c.name for c in adapter.list_columns(table)]
    except Exception:
        return None
    return detect_file_type_by_columns(columns)


def list_source_tables(
    adapter: ConnectionAdapter,
    *,
    file_type: str | None = None,
) -> list[dict[str, Any]]:
    """Таблицы файла-источника (имя, тип, строк) для выбора в просмотре."""
    tables = adapter.list_tables()
    items: list[dict[str, Any]] = []
    for table in tables:
        entry: dict[str, Any] = {"name": table.name, "table_type": table.table_type or "table"}
        try:
            # пробный SELECT проверяет, что таблица читается; COUNT(*) через
            # зеркало адаптера отдает число строк
            adapter.select(f'SELECT * FROM "{table.name}" LIMIT 1')
            count = adapter.select(f'SELECT COUNT(*) AS n FROM "{table.name}"')
            entry["rows"] = int(count.rows[0][0]) if count.rows else 0
        except Exception:
            entry["rows"] = None
        items.append(entry)
    return items


def get_source_data(
    adapter: ConnectionAdapter,
    *,
    table: str | None = None,
    file_type: str | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """Читает таблицу файла-источника и разбирает основные параметры.

    Возвращает исходные колонки/строки и разобранные параметры по
    Temperature_Measure: список строк с позициями, температурой, частотой,
    R/Q/C0/C1/L, Rsp1/Frsp1 (для KH7700/MDT если есть).
    """
    tables = [t.name for t in adapter.list_tables()]
    if not tables:
        raise AppError(
            code="file_sources_no_tables",
            message="В файле-источнике не найдено таблиц",
            http_status=404,
        )
    # Таблица данных по умолчанию - главная таблица типа файла
    default_table = _default_table_for_file_type(file_type, tables)
    target = table or default_table or tables[0]
    if target not in tables and target.casefold() not in {t.casefold() for t in tables}:
        raise AppError(
            code="file_sources_table_missing",
            message=f"Таблица '{target}' не найдена в файле-источнике",
            http_status=404,
        )
    # Каноническое имя (регистр как в файле)
    canonical = next((t for t in tables if t.casefold() == target.casefold()), target)

    result = adapter.select(f'SELECT * FROM "{canonical.replace(chr(34), chr(34)*2)}"')
    columns = [str(name) for name in result.columns]

    # Тип файла по расширению источника, иначе по сигнатуре колонок таблицы:
    # DBF-папка может содержать файлы разных систем (.mdt + .dbf)
    if not file_type:
        file_type = detect_file_type_by_columns(columns)
    rows = _rows_as_dicts(result.rows, columns)
    total = len(rows)
    shown = rows[:limit]

    # Опорная частота Saunders (W2200): fReferenceFrequency из Post Process Data
    reference_freq = _w2200_reference_freq(adapter, tables)

    parsed: list[SourceRow] = []
    extra_columns: list[str] = []
    if file_type == "tts100":
        # Условные колонки файла (F0L_MHZ/FL_MHZ) - только с ненулевыми
        extra_columns = tts100_extra_columns(shown, columns)
        parsed = parse_tts100_rows(shown, columns, extra_cols=extra_columns)
    elif file_type == "kh7700":
        # Условные колонки файла (FL, SSCAN_FS*/SSCAN_RS*) - только с ненулевыми
        extra_columns = kh7700_extra_columns(shown, columns)
        parsed = parse_kh7700_rows(shown, columns, extra_cols=extra_columns)
    elif file_type == "w2200":
        parsed = parse_w2200_rows(shown, columns, reference_freq)
    else:
        # Неизвестный тип - выводим сырые строки без разбора
        parsed = []

    # Сортировка по позиции и температуре (как таблицы Temperature_Measure)
    parsed.sort(
        key=lambda row: (
            _position_sort_key(row.position),
            row.temp if row.temp is not None else -999.0,
        )
    )

    return {
        "table": canonical,
        "file_type": file_type,
        "columns": columns,
        "rows": [{name: json_safe(row.get(name)) for name in columns} for row in shown],
        "total": total,
        "parsed": [
            {
                "position": row.position,
                "temp": row.temp,
                "freq": row.freq,
                "r": row.r,
                "q": row.q,
                "c0": row.c0,
                "c1": row.c1,
                "l": row.l,
                "rsp1": row.rsp1,
                "frsp1": row.frsp1,
                "extra": row.extra or {},
            }
            for row in parsed
        ],
        "extra_columns": extra_columns,
    }


def _default_table_for_file_type(file_type: str | None, tables: list[str]) -> str | None:
    """Главная таблица данных по типу файла (как table_config Make_Measure)."""
    if not file_type:
        return tables[0] if tables else None
    wanted = {
        "tts100": ("2209253", "transat", "tts100"),
        "kh7700": ("kh7700", "021224"),
        "w2200": ("crystal data",),
    }.get(file_type, ())
    folded = {t.casefold(): t for t in tables}
    for want in wanted:
        canonical = folded.get(want)
        if canonical:
            return canonical
    return tables[0] if tables else None


def _w2200_reference_freq(adapter: ConnectionAdapter, tables: list[str]) -> float | None:
    """Опорная частота Saunders W2200 из Post Process Data (fReferenceFrequency)."""
    folded = {t.casefold(): t for t in tables}
    canonical = folded.get("post process data")
    if not canonical:
        return None
    try:
        result = adapter.select(
            'SELECT "fReferenceFrequency" AS freq FROM '
            f'"{canonical.replace(chr(34), chr(34)*2)}" LIMIT 1'
        )
        if result.rows:
            return _to_float(result.rows[0][0])
    except Exception:
        return None
    return None
