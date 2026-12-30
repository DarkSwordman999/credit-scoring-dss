"""Выгрузка таблиц в XLSX (С-16): заголовок, параметры, таблица с автошириной."""
import io
import os
import re
from datetime import date, datetime
from itertools import chain, islice
from urllib.parse import quote

from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.styles import Alignment, Border, Font, NamedStyle, PatternFill, Side
from openpyxl.utils import get_column_letter

THIN = Side(style="thin", color="999999")
_BAD_SHEET = re.compile(r"[\[\]:*?/\\]")           # недопустимы в имени листа Excel
_MAX_DETAIL_ROWS = 1_048_575  # XLSX limit minus one header row
_BAD_FILE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')   # недопустимы в имени файла Windows


def _append_text(ws, values) -> None:
    """User-provided strings are spreadsheet text, never executable formulas."""
    ws.append(values)
    for index, value in enumerate(values, 1):
        if isinstance(value, str):
            ws.cell(row=ws.max_row, column=index).data_type = "s"


def _register_styles(wb: Workbook) -> None:
    """Стили ячеек таблицы регистрируются один раз и назначаются по имени: создание своих объектов рамки
    и формата для каждой ячейки на тысячах строк занимает десятки секунд."""
    border = Border(top=THIN, bottom=THIN, left=THIN, right=THIN)
    for name, fmt in (("cell", "General"), ("cell_num", "#,##0.00"), ("cell_dt", "DD.MM.YYYY HH:MM"),
                      ("cell_d", "DD.MM.YYYY")):
        wb.add_named_style(NamedStyle(name=name, border=border, number_format=fmt))


def _style_rows(ws, min_row: int, numbers: bool) -> None:
    for row in ws.iter_rows(min_row=min_row, max_row=ws.max_row):
        for c in row:
            v = c.value
            if isinstance(v, datetime):
                c.style = "cell_dt"
            elif isinstance(v, date):
                c.style = "cell_d"
            elif numbers and isinstance(v, float):
                c.style = "cell_num"
            else:
                c.style = "cell"


def build(title: str, headers: list[str], rows: list[list], meta: list[tuple[str, str]] | None = None,
          sheet: str = "Отчёт", footer: list[str] | None = None) -> bytes:
    wb = Workbook()
    _register_styles(wb)
    ws = wb.active
    ws.title = _BAD_SHEET.sub("-", sheet)[:31] or "Отчёт"
    _append_text(ws, [title])
    ws["A1"].font = Font(bold=True, size=14)
    for k, v in meta or []:
        _append_text(ws, [k, v])
    _append_text(ws, [])
    head_row = ws.max_row + 1
    _append_text(ws, headers)
    for c in ws[head_row]:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="E3EAF4")
        c.alignment = Alignment(wrap_text=True, vertical="center")
        c.border = Border(top=THIN, bottom=THIN, left=THIN, right=THIN)
    for r in rows:
        _append_text(ws, [_cell(v) for v in r])
    _style_rows(ws, head_row + 1, numbers=True)
    for line in footer or []:
        _append_text(ws, [])
        _append_text(ws, [line])
    for i, h in enumerate(headers, start=1):
        width = max([len(str(h))] + [len(str(_cell(r[i - 1]) or "")) for r in rows[:500] if len(r) >= i])
        ws.column_dimensions[get_column_letter(i)].width = min(max(10, width + 2), 60)
    ws.freeze_panes = ws.cell(row=head_row + 1, column=1)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _cell(v):
    if isinstance(v, float):
        return round(v, 2)
    return v


def response(data: bytes, filename: str) -> Response:
    filename = _BAD_FILE.sub("-", filename)
    return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(filename)}"})


def _write_cell(ws, v, *, header=False, title=False, table=False, numbers=False):
    c = WriteOnlyCell(ws, value=v)
    if isinstance(v, str):
        c.data_type = "s"  # text, including formulas/errors supplied by a user
    if title:
        c.font = Font(bold=True, size=14)
    elif header:
        c.font = Font(bold=True)
        c.fill = PatternFill("solid", fgColor="E3EAF4")
        c.alignment = Alignment(wrap_text=True, vertical="center")
        c.border = Border(top=THIN, bottom=THIN, left=THIN, right=THIN)
    elif table:
        c.style = ("cell_dt" if isinstance(v, datetime) else "cell_d" if isinstance(v, date)
                   else "cell_num" if numbers and isinstance(v, float) else "cell")
    return c


def _cleanup_write_only(wb):
    # openpyxl's public Workbook.close() does not remove unfinished sheet XML.
    # 3.1.5 creates OS-private temp files. Clean only this workbook's writers
    # on failures (including interrupted input iterators), never a global sweep.
    for ws in wb.worksheets:
        writer = getattr(ws, "_writer", None)
        if writer is None:
            continue
        try:
            if not ws.closed:
                ws.close()
        except Exception:
            # XML may already be broken; never claim it was generated.
            pass
        try:
            if os.path.isfile(writer.out):
                writer.cleanup()
        except (OSError, ValueError):
            pass
    wb.close()


def _sheet_name(raw, used):
    base = _BAD_SHEET.sub("-", raw)[:31] or "Таблица"
    name = base
    n = 2
    while name.casefold() in used:
        suffix = f"-{n}"
        name = base[:31 - len(suffix)] + suffix
        n += 1
    used.add(name.casefold())
    return name


def _write_table(wb, t, used):
    rows = iter(t["rows"])
    sample = list(islice(rows, 300))  # bounded width estimation, even for one-pass DB generator
    rows = iter(chain(sample, rows))
    headers = t["headers"]
    widths = [min(max(10, max([len(str(h))] + [len(str(r[i])) for r in sample if len(r) > i]) + 2), 60)
              for i, h in enumerate(headers)]
    start_next = next(rows, None)
    # One sheet even for an empty table. If Excel's row limit is reached, a
    # continuation sheet with the same headers preserves every row explicitly.
    part = 1
    while True:
        raw = t["title"] if part == 1 else f"{t['title'][:24]}-{part}"
        sh = wb.create_sheet(_sheet_name(raw, used))
        for i, width in enumerate(widths, 1):
            sh.column_dimensions[get_column_letter(i)].width = width
        sh.freeze_panes = "A2"
        sh.append([_write_cell(sh, h, header=True) for h in headers])
        count = 0
        while start_next is not None and count < _MAX_DETAIL_ROWS:
            sh.append([_write_cell(sh, _cell(v), table=True) for v in start_next])
            count += 1
            start_next = next(rows, None)
        sh.close()
        if start_next is None:
            break
        part += 1


def build_tables(title: str, meta: list[tuple[str, str]], summary: list[tuple[str, object]],
                 tables: list[dict]) -> bytes:
    """Write-only workbook; tables may provide single-use row generators.

    Returned compressed bytes remain in memory for the existing HTTP response
    contract, but row/cell objects and uncompressed XML do not accumulate.
    """
    wb = Workbook(write_only=True)
    _register_styles(wb)
    try:
        ws = wb.create_sheet("Итоги")
        ws.column_dimensions["A"].width = 40
        ws.column_dimensions["B"].width = 30
        ws.append([_write_cell(ws, title, title=True)])
        for k, v in list(meta) + [("Сформирован", datetime.now().strftime("%d.%m.%Y %H:%M"))] + list(summary):
            ws.append([_write_cell(ws, k), _write_cell(ws, _cell(v))])
        ws.close()
        used = {"итоги"}
        for t in tables:
            _write_table(wb, t, used)
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()
    finally:
        _cleanup_write_only(wb)
