"""Экспорт результатов SQL-запросов в форматы CSV и XLSX (P3.10)."""

from __future__ import annotations

import csv
import io
import json
import re
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Font

from app.services.tables import json_safe


def _cell_value(value: Any) -> Any:
    if value is None:
        return ""
    safe = json_safe(value)
    if isinstance(safe, list | dict):
        return str(safe)
    return safe


def export_rows_to_csv(columns: list[str], rows: list[list[Any]]) -> bytes:
    """Формирует CSV (UTF-8 с BOM) для набора колонок и строк."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow([_cell_value(cell) for cell in row])
    return buffer.getvalue().encode("utf-8-sig")


def export_rows_to_xlsx(
    columns: list[str],
    rows: list[list[Any]],
    *,
    sheet_name: str = "Result",
) -> bytes:
    """Формирует Excel-книгу .xlsx в памяти с заголовком и автошириной колонок."""
    wb = Workbook()
    ws = wb.active
    assert ws is not None
    ws.title = (sheet_name or "Result")[:31]
    ws.freeze_panes = "A2"

    ws.append(list(columns))
    bold_font = Font(bold=True)
    for cell in ws[1]:
        cell.font = bold_font

    widths = [max(10, len(str(col)) + 2) for col in columns]
    for row in rows:
        normalized = [None if val is None else _cell_value(val) for val in row]
        ws.append(normalized)
        for idx, val in enumerate(normalized):
            if idx < len(widths) and val is not None:
                widths[idx] = min(50, max(widths[idx], len(str(val)) + 2))

    for idx, width in enumerate(widths, start=1):
        col_letter = ws.cell(row=1, column=idx).column_letter
        ws.column_dimensions[col_letter].width = width

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


# -----------------------------------------------------Несколько таблиц в файле


def _sheet_title(name: str, used: set[str], index: int) -> str:
    """Имя листа Excel: до 31 символа, без запрещенных символов, уникальное."""
    clean = re.sub(r"[\[\]:*?/\\]+", "_", str(name or "")).strip() or f"Table{index}"
    title = clean[:31]
    suffix = 1
    while title.lower() in used:
        tail = f"_{suffix}"
        title = clean[: 31 - len(tail)] + tail
        suffix += 1
    used.add(title.lower())
    return title


def export_tables_to_csv(tables: list[tuple[str, list[str], list[list[Any]]]]) -> bytes:
    """CSV по нескольким таблицам данных одного файла измерений (задача 6.5).

    Одна таблица - обычный CSV без служебных колонок. Несколько таблиц
    (Saunders, ТЧХ2200) - общий заголовок из колонки «Table» и объединения
    колонок всех таблиц; строка каждой таблицы выравнивается по нему.
    """
    if len(tables) == 1:
        _, columns, rows = tables[0]
        return export_rows_to_csv(list(columns), rows)

    columns: list[str] = ["Table"]
    for _, table_columns, _rows in tables:
        for name in table_columns:
            if name not in columns:
                columns.append(name)
    out_rows: list[list[Any]] = []
    for name, table_columns, rows in tables:
        positions = [columns.index(col) for col in table_columns]
        for row in rows:
            values = ["" for _ in columns]
            values[0] = name
            for pos, value in zip(positions, row, strict=False):
                values[pos] = value
            out_rows.append(values)
    return export_rows_to_csv(columns, out_rows)


def export_tables_to_xlsx(
    tables: list[tuple[str, list[str], list[list[Any]]]],
    *,
    default_sheet: str = "Data",
) -> bytes:
    """XLSX по нескольким таблицам данных одного файла измерений (задача 6.5).

    Каждая таблица - отдельный лист; имя листа - имя таблицы (для одной
    таблицы лист называется default_sheet, как у обычного экспорта).
    """
    wb = Workbook()
    wb.remove(wb.active)
    used: set[str] = set()
    for index, (name, columns, rows) in enumerate(tables, start=1):
        ws = wb.create_sheet(
            title=_sheet_title(name if len(tables) > 1 else default_sheet, used, index)
        )
        ws.freeze_panes = "A2"
        ws.append(list(columns))
        bold_font = Font(bold=True)
        for cell in ws[1]:
            cell.font = bold_font

        widths = [max(10, len(str(col)) + 2) for col in columns]
        for row in rows:
            normalized = [None if val is None else _cell_value(val) for val in row]
            ws.append(normalized)
            for idx, val in enumerate(normalized):
                if idx < len(widths) and val is not None:
                    widths[idx] = min(50, max(widths[idx], len(str(val)) + 2))
        for idx, width in enumerate(widths, start=1):
            col_letter = ws.cell(row=1, column=idx).column_letter
            ws.column_dimensions[col_letter].width = width
    if not wb.sheetnames:
        wb.create_sheet(title=default_sheet[:31])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def export_tables_to_json(
    tables: list[tuple[str, list[str], list[list[Any]]]],
) -> bytes:
    """JSON по нескольким таблицам данных одного файла измерений (Этап 28).

    Формат конвертера файлов (services/file_convert.py):
    {"table_count": N, "tables": [{"name", "columns", "rows"}, ...]} -
    файл читается конвертером и страницей «Конвертер файлов» обратно.
    Значения приводятся к JSON-виду json_safe (даты ISO, Decimal строкой,
    байты hex).
    """
    payload = {
        "table_count": len(tables),
        "tables": [
            {
                "name": name,
                "columns": list(columns),
                "rows": [[json_safe(cell) for cell in row] for row in rows],
            }
            for name, columns, rows in tables
        ],
    }
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")
