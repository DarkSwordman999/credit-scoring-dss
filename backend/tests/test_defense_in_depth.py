"""Regression tests for literal filters, spreadsheet text, approved integration origins."""
from io import BytesIO

import pytest
from openpyxl import load_workbook
from sqlalchemy import select, literal
from creditdss.services import integration, xlsx
from creditdss.config import get_settings


def test_excel_strings_are_never_formulas():
    values = ["=1+1", "+2", "-3", "@text", "#N/A"]
    for payload in [
        xlsx.build("test", ["v"], [[v] for v in values]),
        xlsx.build_tables("test", [], [], [{"title": "data", "headers": ["v"], "rows": [[v] for v in values]}]),
    ]:
        wb = load_workbook(BytesIO(payload))
        cells = [c for ws in wb for row in ws.iter_rows() for c in row if c.value in values]
        assert [c.value for c in cells] == values
        assert all(c.data_type == "s" for c in cells)


def test_literal_search(session):
    from creditdss import db
    with db.session() as s:
        for value in ["%", "_", "a'b", "\\"]:
            assert not s.scalar(select(literal("ordinary").icontains(value, autoescape=True)))
            assert s.scalar(select(literal("prefix" + value + "suffix").icontains(value, autoescape=True)))


def test_integration_origin_rejects_unapproved_without_network(monkeypatch):
    monkeypatch.setattr(get_settings(), "integration_allowed_origins", "https://approved.example")
    integration.validate_integration_url("https://approved.example/report")
    for url in ["http://approved.example", "https://other.example", "https://approved.example@other.example",
                "https://approved.example:444", "https://approved.example/#fragment", "https://127.0.0.1"]:
        with pytest.raises(ValueError):
            integration.validate_integration_url(url)
