"""Экспорт результатов SQL-запросов в форматы CSV и XLSX (P3.10)."""

from __future__ import annotations

import csv
import io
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
