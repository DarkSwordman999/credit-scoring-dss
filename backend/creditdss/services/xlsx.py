"""Выгрузка таблиц в XLSX (С-16): заголовок, параметры, таблица с автошириной."""
import io
import re
from datetime import date, datetime
from urllib.parse import quote

from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, NamedStyle, PatternFill, Side
from openpyxl.utils import get_column_letter

THIN = Side(style="thin", color="999999")
_BAD_SHEET = re.compile(r"[\[\]:*?/\\]")           # недопустимы в имени листа Excel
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


def build_tables(title: str, meta: list[tuple[str, str]], summary: list[tuple[str, object]],
                 tables: list[dict]) -> bytes:
    """Отчёт из нескольких таблиц: первый лист — параметры и итоги, далее лист на каждую таблицу."""
    wb = Workbook()
    _register_styles(wb)
    ws = wb.active
    ws.title = "Итоги"
    _append_text(ws, [title])
    ws["A1"].font = Font(bold=True, size=14)
    for k, v in list(meta) + [("Сформирован", datetime.now().strftime("%d.%m.%Y %H:%M"))] + list(summary):
        _append_text(ws, [k, _cell(v)])
    ws.column_dimensions["A"].width = 40
    ws.column_dimensions["B"].width = 30
    used = {"Итоги"}
    for t in tables:
        name = _BAD_SHEET.sub("-", t["title"])[:31] or "Таблица"
        while name in used:
            name = name[:28] + f"-{len(used)}"
        used.add(name)
        sh = wb.create_sheet(name)
        _append_text(sh, t["headers"])
        for c in sh[1]:
            c.font = Font(bold=True)
            c.fill = PatternFill("solid", fgColor="E3EAF4")
            c.alignment = Alignment(wrap_text=True, vertical="center")
            c.border = Border(top=THIN, bottom=THIN, left=THIN, right=THIN)
        for r in t["rows"]:
            _append_text(sh, [_cell(v) for v in r])
        _style_rows(sh, 2, numbers=False)
        for i, h in enumerate(t["headers"], start=1):
            width = max([len(str(h))] + [len(str(r[i - 1])) for r in t["rows"][:300] if len(r) >= i])
            sh.column_dimensions[get_column_letter(i)].width = min(max(10, width + 2), 60)
        sh.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
