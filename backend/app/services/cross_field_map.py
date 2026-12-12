"""Сопоставление полей перекрестной синхронизации (Этап 14).

Переносит на Python логику сопоставления колонок из Java-проекта Main
(src/java/Admin/DB/Sync/MSSQL/SyncLots.java):

- setTables(): пары имен таблиц mySQL -> MSSQL (LotRK ->
  ИзвещенияЗаказыНомераИзделий, nomeklatura_rk -> Номенклатура и т.д.);
- LotsFields(): явная карта полей таблицы LotRK (mySQL -> MSSQL);
- getTableFields(): слияние полей по ПОЗИЦИЯМ колонок - MSSQL-колонка
  на i-м месте сопоставляется mySQL-колонке на i-м месте
  (Utility.ArrayList_To_HashMap(tempMS, tempSql)); при несовпадении числа
  колонок Java пишет «ОШИБКА Несовпадения полей приемной таблицы и таблицы
  источника» и возвращает пустую карту - здесь при несовпадении выполняется
  откат к сопоставлению по именам без учета регистра;
- ChangeFieldsAR(): переименование ключей строк по карте.

Отдельная логика (Этап 14): map-таблица с полями. Если в одной из двух баз
(сначала в приемнике, затем в источнике) существует таблица сопоставления
полей, карта берется из нее. Имя таблицы задается ключом app_settings
«cross_sync.field_map_table» (по умолчанию TableFields); ожидаемые колонки
распознаются без учета регистра:

- таблица: table | table_name | tablename | name;
- поле источника: source | src | source_field | source_column | col_source
  либо mysql (для пар mysql <-> mssql);
- поле приемника: target | dst | target_field | target_column | col_target
  либо mssql.

Строки фильтруются по имени таблицы (без учета регистра): совпадает имя
на стороне источника, имя на стороне приемника либо пара из setTables().

Порядок разрешения карты в прогоне (resolve_column_map):

1. явная карта column_map из запроса/UI;
2. map-таблица с полями в одной из баз;
3. встроенная карта LotsFields для пары LotRK (как switch по Table в Java);
4. позиционное слияние по числу колонок (getTableFields);
5. сопоставление по именам без учета регистра (обратная совместимость).
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

from app.services.app_settings import get_setting
from app.services.sql_dialect import qualify_table, quote_ident

logger = logging.getLogger(__name__)

# ---------- Встроенные карты из SyncLots.java ----------

# Пары таблиц mySQL -> MSSQL (SyncLots.setTables())
BUILTIN_TABLE_PAIRS: dict[str, str] = {
    "Извещение": "ИзвещениеЗаказЗапрос1",
    "msk_rk": "мск",
    "DEPARTMENT": "DEPARTMENT",
    "nomeklatura_rk": "Номенклатура",
    "resonatorType_RQ": "НомРКНомера",
    "LotRK": "ИзвещенияЗаказыНомераИзделий",
}

# Явная карта полей таблицы LotRK (SyncLots.LotsFields()), mySQL -> MSSQL;
# дополнена парой Numbers <-> НомераИзделий, используемой JoinData
LOT_RK_FIELD_MAP: dict[str, str] = {
    "ID": "Код",
    "LotCode": "КодПартииЗаказаRQ",
    "Numbers": "НомераИзделий",
    "Count": "Количество",
    "Извещение": "КодПартииИзвещенияRQ",
    "Use": "Включить",
}

# Имя map-таблицы по умолчанию (ключ app_settings: cross_sync.field_map_table)
DEFAULT_FIELD_MAP_TABLE = "TableFields"

# Кандидаты имен колонок map-таблицы (без учета регистра)
_TABLE_COLUMN_CANDIDATES = ("table", "table_name", "tablename", "name")
_SOURCE_COLUMN_CANDIDATES = (
    "source",
    "src",
    "source_field",
    "source_column",
    "col_source",
    "mysql",
)
_TARGET_COLUMN_CANDIDATES = (
    "target",
    "dst",
    "target_field",
    "target_column",
    "col_target",
    "mssql",
)


def builtin_target_table(mysql_table: str) -> str | None:
    """MSSQL-имя таблицы из setTables() или None, если пары нет."""
    return BUILTIN_TABLE_PAIRS.get(mysql_table) or BUILTIN_TABLE_PAIRS.get(mysql_table.casefold())


def builtin_field_map(mysql_table: str) -> dict[str, str] | None:
    """Встроенная карта полей (LotsFields) для известной таблицы."""
    folded = mysql_table.casefold()
    if folded == "lotrk":
        return dict(LOT_RK_FIELD_MAP)
    return None


def positional_field_map(
    source_columns: list[str],
    target_columns: list[str],
) -> tuple[dict[str, str] | None, str | None]:
    """Слияние полей по позициям колонок (getTableFields + ArrayList_To_HashMap).

    Возвращает (карта source -> target | None, причина отказа). При несовпадении
    числа колонок карта не строится - как «ОШИБКА Несовпадения полей» в Java,
    вызывающий код откатывается к сопоставлению по именам.
    """
    if not source_columns or not target_columns:
        return None, "нет списка колонок"
    if len(source_columns) != len(target_columns):
        return None, (
            f"несовпадение числа полей: источник {len(source_columns)}, "
            f"приемник {len(target_columns)} (как ОШИБКА Несовпадения полей в Java)"
        )
    # direction: источник -> приемник; в Java карта хранится mssql -> mysql
    # (ключи tempMS, значения tempSql), направление задается порядком аргументов
    return dict(zip(source_columns, target_columns, strict=True)), None


# ---------- Map-таблица с полями в одной из баз ----------


def _pick_column(actual: dict[str, str], candidates: tuple[str, ...]) -> str | None:
    for candidate in candidates:
        actual_name = actual.get(candidate)
        if actual_name is not None:
            return actual_name
    return None


def _detect_map_table_columns(adapter: Any, map_table: str, database: str | None) -> dict[str, str]:
    """Фактические имена ролей колонок map-таблицы; пусто, если таблицы нет."""
    with contextlib.suppress(Exception):
        columns = {
            c.name.casefold(): c.name for c in adapter.list_columns(map_table, database=database)
        }
        if not columns:
            return {}
        detected: dict[str, str] = {}
        table_col = _pick_column(columns, _TABLE_COLUMN_CANDIDATES)
        source_col = _pick_column(columns, _SOURCE_COLUMN_CANDIDATES)
        target_col = _pick_column(columns, _TARGET_COLUMN_CANDIDATES)
        if table_col and source_col and target_col:
            detected["table"] = table_col
            detected["source"] = source_col
            detected["target"] = target_col
        return detected
    return {}


def load_field_map_from_db(
    source_adapter: Any,
    target_adapter: Any,
    *,
    source_kind: str,
    target_kind: str,
    source_table: str,
    target_table: str,
    source_database: str | None,
    target_database: str | None,
    db_path: Any = None,
    map_table: str | None = None,
) -> dict[str, Any]:
    """Читает карту полей из map-таблицы в одной из двух баз (отдельная логика).

    Приемник проверяется первым: карта описывает приемник, а он обычно
    доступен только для записи тому же процессу. Направление карты:
    - колонки вида source/target - источник -> приемник прогона;
    - колонки вида mysql/mssql - направление определяется типами подключений.

    Возвращает {"map": {...}|None, "side": "...", "table": "...", "reason": str|None}.
    """
    table_name = (
        (map_table or "").strip()
        or (
            get_setting("cross_sync.field_map_table", db_path=db_path) or DEFAULT_FIELD_MAP_TABLE
        ).strip()
        or DEFAULT_FIELD_MAP_TABLE
    )
    sides = (
        ("target", target_adapter, target_kind, target_database),
        ("source", source_adapter, source_kind, source_database),
    )
    table_names = {source_table.casefold(), target_table.casefold()}
    builtin_pair = builtin_target_table(source_table)
    if builtin_pair:
        table_names.add(builtin_pair.casefold())
    for side, adapter, kind, database in sides:
        if not _table_present(adapter, table_name, database):
            continue
        roles = _detect_map_table_columns(adapter, table_name, database)
        if not roles:
            return {
                "map": None,
                "side": side,
                "table": table_name,
                "reason": "нет ожидаемых колонок",
            }
        # Является ли карта «mysql/mssql» (по типам подключений) или «source/target»
        mysql_named = roles["source"].casefold() in {"mysql"} or roles["target"].casefold() in {
            "mssql"
        }
        rows: list[dict[str, Any]] = []
        try:
            qualified = qualify_table(kind, table_name, database=database)
            select_list = ", ".join(quote_ident(kind, name) for name in roles.values())
            rows = adapter.select(f"SELECT {select_list} FROM {qualified}").rows
        except Exception as exc:  # noqa: BLE001 - карта необязательна
            return {
                "map": None,
                "side": side,
                "table": table_name,
                "reason": f"ошибка чтения: {exc}",
            }
        result: dict[str, str] = {}
        for row in rows:
            record = dict(zip(roles.values(), row, strict=False))
            mapped_table = _as_text(record.get(roles["table"]))
            if mapped_table is None or mapped_table.casefold() not in table_names:
                continue
            source_field = _as_text(record.get(roles["source"]))
            target_field = _as_text(record.get(roles["target"]))
            if not source_field or not target_field:
                continue
            if mysql_named:
                # карта задана как mysql -> mssql; приводим к направлению прогона
                if source_kind == "mysql":
                    result[source_field] = target_field
                else:
                    result[target_field] = source_field
            else:
                result[source_field] = target_field
        if not result:
            return {
                "map": None,
                "side": side,
                "table": table_name,
                "reason": f"нет строк для таблицы {source_table}",
            }
        return {"map": result, "side": side, "table": table_name, "reason": None}
    return {"map": None, "side": None, "table": table_name, "reason": "map-таблица не найдена"}


def _table_present(adapter: Any, table: str, database: str | None) -> bool:
    with contextlib.suppress(Exception):
        folded = table.casefold()
        for item in adapter.list_tables(database=database):
            if (item.table_type or "table") == "table" and item.name.casefold() == folded:
                return True
    return False


def _as_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


# ---------- Общая цепочка разрешения карты ----------


def resolve_column_map(
    *,
    explicit: dict[str, str] | None,
    source_columns: list[str],
    target_columns: list[str],
    source_table: str,
    target_table: str,
    source_kind: str,
    target_kind: str,
    source_adapter: Any,
    target_adapter: Any,
    source_database: str | None = None,
    target_database: str | None = None,
    db_path: Any = None,
) -> tuple[dict[str, str], str, dict[str, Any]]:
    """Полная цепочка разрешения карты полей (см. докстринг модуля).

    Возвращает (карта source -> target, имя стратегии, сведения для лога).
    Стратегии: explicit | map_table | builtin_lots_fields | positional |
    by_name.
    """
    if explicit:
        clean = {str(k): str(v) for k, v in explicit.items() if k and v}
        if clean:
            return clean, "explicit", {"reason": None}

    db_map = load_field_map_from_db(
        source_adapter,
        target_adapter,
        source_kind=source_kind,
        target_kind=target_kind,
        source_table=source_table,
        target_table=target_table,
        source_database=source_database,
        target_database=target_database,
        db_path=db_path,
    )
    if db_map["map"]:
        return (
            dict(db_map["map"]),
            "map_table",
            {"side": db_map["side"], "table": db_map["table"], "reason": None},
        )

    builtin = builtin_field_map(source_table) or builtin_field_map(target_table)
    if builtin:
        # встроенная карта задана mysql -> mssql; направление по типам подключений
        if source_kind == "mysql":
            return dict(builtin), "builtin_lots_fields", {"reason": None}
        return {v: k for k, v in builtin.items()}, "builtin_lots_fields", {"reason": None}

    positional, reason = positional_field_map(source_columns, target_columns)
    if positional:
        return positional, "positional", {"reason": None}
    return _fold_by_name(source_columns, target_columns), "by_name", {"reason": reason}


def _fold_by_name(source_columns: list[str], target_columns: list[str]) -> dict[str, str]:
    """Сопоставление по именам без учета регистра (обратная совместимость)."""
    target_folded = {name.casefold(): name for name in target_columns}
    result: dict[str, str] = {}
    for name in source_columns:
        match = target_folded.get(name.casefold())
        if match is not None:
            result[name] = match
        else:
            result[name] = name
    return result
