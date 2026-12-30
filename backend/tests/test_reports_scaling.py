"""Deterministic engineering fixtures, never training data or applicant cohorts."""
from datetime import date, datetime, timedelta
from io import BytesIO
from collections import defaultdict

import pytest
from openpyxl import load_workbook
from sqlalchemy import event, select, update
from sqlalchemy.orm import Session

from creditdss import db
from creditdss.models import Application, Client, Decision, Employment, Loan, Product, ScoringResult, User
from creditdss.services import reports, xlsx, pdf, outcomes

DAY = date(2024, 2, 29)
START = datetime(2024, 2, 29)


@pytest.fixture
def records(session):
    with db.session() as s:
        c = Client(last_name="Fixture", first_name="Name", middle_name="", birth_date=date(1980, 1, 1),
                   passport_series="9900", passport_number="000001")
        c2 = Client(last_name="=formula", first_name="", middle_name="", birth_date=date(1980, 1, 1),
                    passport_series="9900", passport_number="000002")
        s.add_all([c, c2]); s.flush()
        em = Employment(client_id=c.id)
        em2 = Employment(client_id=c2.id)
        s.add_all([em, em2]); s.flush()
        products = s.scalars(select(Product).order_by(Product.id)).all()[:2]
        u1 = User(login="reports_fixture_a", full_name="=staff", role="underwriter")
        u2 = User(login="reports_fixture_b", full_name="=staff", role="underwriter")
        s.add_all([u1, u2]); s.flush()
        apps = []
        statuses = ("issued", "rejected", "client_refused", "issued", "approved", "issued")
        # Equal timestamps, out-of-order IDs vs chronology, latest scoring by ID
        # not time, upper median around a 0.05h boundary, independent user IDs.
        for i, status in enumerate(statuses):
            at = START + timedelta(seconds=2 if i == 0 else 0)
            borrower, job = (c2, em2) if i == 4 else (c, em)
            a = Application(number=f"FIX-{i}", client_id=borrower.id, employment_id=job.id,
                product_id=products[i % 2].id, amount=100_000 + i * .01, term_months=24,
                status=status, channel="online" if i % 2 else "office", created_at=at,
                registered_at=None, decided_at=at + timedelta(seconds=180, microseconds=i - 3))
            s.add(a); s.flush(); apps.append(a.id)
            if i != 2:
                s.add(ScoringResult(application_id=a.id, created_at=at + timedelta(days=1), risk_class="E", recommendation="reject")); s.flush()
                s.add(ScoringResult(application_id=a.id, created_at=at, risk_class=None if i == 1 else "A", recommendation="reject" if i == 1 else "approve"))
            s.add(Decision(application_id=a.id, user_id=(u1.id if i % 2 else u2.id), stage="underwriter",
                           recommendation="approve", outcome="committee" if i == 3 else "reject" if i == 1 else "approve",
                           created_at=at))
            if status == "issued":
                observed = {0: date(2025, 2, 28), 3: date(2025, 2, 27), 5: date.today() + timedelta(days=1)}[i]
                s.add(Loan(application_id=a.id, contract_number=f"FIX-LOAN-{i}", issued_at=DAY,
                           amount=10_000 + i * .01, term_months=24, rate=1., max_dpd_12m=90,
                           outcome_observed_through=observed))
        s.commit()
        return apps, c.id, em.id, products[0].id


def _get(kind, masked=False, **kw):
    with db.session() as s, reports.snapshot(s):
        return reports.build(s, kind, DAY, DAY, masked=masked, **kw)


def test_aggregates_order_filters_and_masking(records):
    app = _get("applications")
    assert app["summary"] == [("Заявок", 6), ("Запрошено, руб.", 600000.15)]
    rows = app["tables"][-1]["rows"]
    assert [r[0] for r in rows] == ["FIX-1", "FIX-2", "FIX-3", "FIX-4", "FIX-5", "FIX-0"]
    assert [r[6] for r in rows] == [None, None, "A", "A", "A", "A"]
    assert rows[0][7] == "Отказать" and rows[1][7] is None
    assert rows[3][2] == "=formula"
    assert [t[0] for t in app["tables"][1]["rows"]] == ["Онлайн", "Офис"]
    assert [t[1] for t in app["tables"][0]["rows"]] == [3, 1, 1, 1]
    masked = _get("applications", masked=True)
    assert masked["summary"] == app["summary"]
    assert masked["tables"][-1]["rows"][3][2] == "=***"
    assert "Fixture Name" not in str(masked)
    assert _get("applications", detail_limit=2)["tables"][-1] == {
        **app["tables"][-1], "rows": rows[:2], "total_rows": 6}
    decision = _get("decisions")
    assert decision["summary"][:4] == [("Решений по заявкам", 6), ("Одобрено", 5), ("Уровень одобрения, %", 83.3),
                                       ("Передано на кредитный комитет", 1)]
    durations = [180 / 3600 + i / 3_600_000_000 for i in range(-3, 3)]
    assert decision["summary"][-1] == ("Медиана времени до решения, ч", round(durations[len(durations)//2], 1))
    assert decision["tables"][1]["rows"] == [["=staff", 6, 1, 20.0, 1]]
    assert len(_get("decisions", masked=True)["tables"][1]["rows"]) == 2
    portfolio = _get("portfolio")
    assert portfolio["summary"] == [("Выдано кредитов", 3), ("Сумма выдач, руб.", 30000.08),
                                    ("С подтверждённым окном 12 мес.", 1), ("Просрочка 90+ за 12 мес., %", 100.0)]
    with db.session() as s:
        assert sum(outcomes.known(l) for l in s.scalars(select(Loan))) == 1
    with db.session() as s, reports.snapshot(s):
        empty = reports.build(s, "applications", date(2022, 1, 1), date(2022, 1, 1))
        assert empty["summary"] == [("Заявок", 0), ("Запрошено, руб.", 0.0)] and empty["tables"][-1]["rows"] == []


def test_keyset_snapshot_survives_concurrent_insert_and_update(records, monkeypatch):
    ids, client_id, employment_id, product_id = records
    monkeypatch.setattr(reports, "PAGE_SIZE", 2)
    baseline = _get("applications")["tables"][-1]["rows"]
    with db.session() as s, reports.snapshot(s):
        rep = reports.build(s, "applications", DAY, DAY, detail_stream=True)
        rows = rep["tables"][-1]["rows"]
        first = [next(rows), next(rows)]
        with db.session() as writer:
            writer.add(Application(number="FIX-new", client_id=client_id, employment_id=employment_id,
                    product_id=product_id, amount=1., term_months=12, status="rejected", created_at=START))
            writer.execute(update(Application).where(Application.id == ids[-1]).values(amount=123.45))
            writer.commit()
        assert first + list(rows) == baseline
        assert rep["summary"][0][1] == len(baseline)
    updated = _get("applications")["tables"][-1]["rows"]
    assert len(updated) == len(baseline) + 1 and any(r[0] == "FIX-new" for r in updated)


def test_pdf_prelimit_no_extra_detail_selects_and_stream_xlsx(records, monkeypatch):
    monkeypatch.setattr(reports, "PAGE_SIZE", 2)
    selects = []
    def count(conn, cursor, statement, params, context, executemany):
        if "applications.number" in statement:
            selects.append(statement)
    event.listen(db.engine(), "before_cursor_execute", count)
    try:
        rep = _get("applications", detail_limit=3, masked=True)
        assert len(selects) == 2 and all("LIMIT" in q for q in selects)
        assert all("clients.first_name" not in q and "clients.middle_name" not in q and "passport" not in q for q in selects)
        assert rep["tables"][-1]["total_rows"] == 6 and len(rep["tables"][-1]["rows"]) == 3
        monkeypatch.setattr(pdf, "MAX_ROWS", 3)
        data = pdf.build(rep["title"], rep["meta"], rep["tables"])
        assert data[:4] == b"%PDF"
        selects.clear()
        with db.session() as s, reports.snapshot(s):
            r = reports.build(s, "applications", DAY, DAY, detail_stream=True)
            assert not selects  # generator has not fetched the first page yet
            data = xlsx.build_tables(r["title"], r["meta"], r["summary"], r["tables"])
        assert len(selects) == 4
    finally:
        event.remove(db.engine(), "before_cursor_execute", count)
    book = load_workbook(BytesIO(data), read_only=True, data_only=False)
    try:
        sheet = book["Заявки"]
        values = list(sheet.iter_rows())
        assert len(values) == 7 and values[4][2].value == "=formula" and values[4][2].data_type == "s"
    finally:
        book.close()


def test_streamed_workbook_continuations_and_cleanup(monkeypatch):
    from openpyxl.worksheet._writer import ALL_TEMP_FILES
    monkeypatch.setattr(xlsx, "_MAX_DETAIL_ROWS", 2)
    data = xlsx.build_tables("test", [], [], [{"title": "T", "headers": ["one"], "rows": ([str(i)] for i in range(5))}])
    book = load_workbook(BytesIO(data), read_only=True)
    try:
        assert book.sheetnames == ["Итоги", "T", "T-2", "T-3"]
        assert [r[0] for sh in book.worksheets[1:] for r in list(sh.values)[1:]] == list("01234")
    finally:
        book.close()
    previous = set(ALL_TEMP_FILES)
    def interrupted():
        for i in range(301):
            yield [i]
        raise ValueError("controlled interrupted generator")
    with pytest.raises(ValueError, match="controlled"):
        xlsx.build_tables("test", [], [], [{"title": "T", "headers": ["one"], "rows": interrupted()}])
    assert set(ALL_TEMP_FILES) == previous


def test_optional_detail_pages_preserve_summary_and_cursor(records):
    from creditdss.errors import DomainError
    original = _get("applications", masked=True)
    combined, cursor = [], None
    for _ in range(3):
        page = _get("applications", masked=True, detail_limit=2, detail_page=True, detail_after=cursor)
        assert page["summary"] == original["summary"]
        details = page["tables"][-1]
        assert details["total_rows"] == 6 and len(details["rows"]) == 2
        combined.extend(details["rows"])
        key = details["next_cursor"]
        cursor = (datetime.fromisoformat(key["created_at"]), key["id"]) if key else None
    assert cursor is None and combined == original["tables"][-1]["rows"]
    with pytest.raises(DomainError, match="Курсор"):
        _get("applications", detail_after=(START, 1))
    with pytest.raises(DomainError, match="Недопустимый курсор"):
        _get("applications", detail_limit=2, detail_page=True, detail_after=(datetime(2020, 1, 1), 1))
