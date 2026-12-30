"""Отчёты СППР: агрегаты в СУБД, детализация конечными порциями и единый снимок."""
from collections import Counter, defaultdict
from contextlib import contextmanager
from datetime import date, datetime

from sqlalchemy import BigInteger, Date, and_, case, cast, func, literal, literal_column, select, text, tuple_, type_coerce
from sqlalchemy.orm import Session

from ..errors import DomainError
from . import stability
from ..models import (RECOMMENDATIONS, STATUSES, Application, Client, Decision, Loan, MonitoringReport,
                      Product, ScoringModel, ScoringResult, User)

KINDS = {
    "applications": "Отчёт по заявкам",
    "decisions": "Решения и уровень одобрения",
    "portfolio": "Качество кредитного портфеля",
    "model": "Качество и стабильность методики оценки",
}

CHANNELS = {"office": "Офис", "online": "Онлайн"}
PAGE_SIZE = 1000
_FINAL = ("approved", "rejected", "issued", "client_refused")
_DECISIONS = ("approve", "approve_changed", "reject", "committee")


@contextmanager
def snapshot(db: Session):
    """One read snapshot covering aggregates, all pages and workbook generation.

    Call before the first SELECT on the report session. Do not mix audit writes
    into it. At exit the read transaction is closed before the caller logs the
    result. PostgreSQL uses REPEATABLE READ READ ONLY; SQLite deferred WAL read.
    """
    if db.in_transaction() or db.new or db.dirty or db.deleted:
        raise DomainError("Отчёт требует отдельной транзакции чтения")
    try:
        if db.get_bind().dialect.name == "postgresql":
            db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            db.execute(text("SET TRANSACTION READ ONLY"))
        else:
            db.connection()  # application's SQLite deferred BEGIN; no write lock
        yield
    finally:
        db.rollback()


def _bounds(date_from: date, date_to: date) -> tuple[datetime, datetime]:
    if date_from > date_to:
        raise DomainError("Начало периода позже конца")
    return datetime.combine(date_from, datetime.min.time()), datetime.combine(date_to, datetime.max.time())


def _group_latest(cohort, application_key):
    # Historical selection is max(result.id), independent of wall-clock order.
    # Aggregate only the already filtered page/cohort; no correlated subplan
    # whose join strategy can swing drastically under PostgreSQL statistics.
    return (select(ScoringResult.application_id, func.max(ScoringResult.id).label("score_id"))
            .join(cohort, application_key == ScoringResult.application_id)
            .group_by(ScoringResult.application_id).subquery())


def _pct(a: int, b: int) -> float | None:
    return round(a / b * 100, 1) if b else None


def _cents(field):
    # Money is NUMERIC(14,2). Sum integral cents in the database; avoids
    # accumulated binary float error on SQLite and yields exact cents on PG.
    return cast(func.round(field * 100), BigInteger)


def _rub(cents) -> float:
    return round(int(cents or 0) / 100, 2)


def build(db: Session, kind: str, date_from: date, date_to: date, masked: bool = False, *,
          detail_limit: int | None = None, detail_stream: bool = False, detail_page: bool = False,
          detail_after: tuple[datetime, int] | None = None) -> dict:
    """Default JSON remains complete. PDF caller supplies detail_limit; XLSX
    caller supplies detail_stream and must consume it inside snapshot(db).
    """
    if kind not in KINDS:
        raise DomainError("Неизвестный вид отчёта")
    if detail_limit is not None and (type(detail_limit) is not int or detail_limit < 1):
        raise DomainError("Недопустимый лимит детализации")
    start, end = _bounds(date_from, date_to)
    if detail_after is not None and not detail_page:
        raise DomainError("Курсор допустим только при постраничном отчёте", status=422)
    if detail_page:
        if kind != "applications" or detail_stream or detail_limit is None or detail_limit > 1000:
            raise DomainError("Страница допустима только для детализации заявок (до 1000 строк)", status=422)
        if detail_after is not None:
            at, ident = detail_after
            if (not isinstance(at, datetime) or at.tzinfo is not None or not start <= at <= end
                    or type(ident) is not int or not 1 <= ident <= 2**63 - 1):
                raise DomainError("Недопустимый курсор отчёта", status=422)
    rep = {"kind": kind, "title": KINDS[kind], "meta": [("Период", f"{date_from:%d.%m.%Y} — {date_to:%d.%m.%Y}")],
           "summary": [], "tables": []}
    if kind == "applications":
        return _applications(db, start, end, rep, masked, detail_limit, detail_stream, detail_page, detail_after)
    return {"decisions": _decisions, "portfolio": _portfolio, "model": _model}[kind](db, start, end, rep, masked)


def _application_details(db, start, end, masked, limit=None, after=None, include_key=False):
    # No passport, contacts, income, or employee fields selected. For masked
    # exports even the full last/first/middle name never crosses the DB boundary.
    names = [func.substr(Client.last_name, 1, 1).label("name_initial")] if masked else [
        Client.last_name, Client.first_name, Client.middle_name]
    # Select a finite application page BEFORE looking up scoring results. On
    # PostgreSQL the former outer correlated join could re-plan badly after a
    # keyset cursor and repeatedly scan a large scoring relation. Reuse an
    # explicitly materialized bounded page and aggregate only its score IDs.
    base = (select(Application.id, Application.number, Application.created_at, Application.client_id,
                   Application.product_id, Application.amount, Application.term_months, Application.status)
            .where(Application.created_at >= start, Application.created_at <= end)
            .order_by(Application.created_at, Application.id))
    last = after
    remaining = limit
    while remaining is None or remaining > 0:
        size = min(PAGE_SIZE, remaining) if remaining is not None else PAGE_SIZE
        bounded = base if last is None else base.where(
            tuple_(Application.created_at, Application.id) > tuple_(literal(last[0]), literal(last[1])))
        page = bounded.limit(size).cte("report_page").prefix_with("MATERIALIZED", dialect="postgresql")
        latest = _group_latest(page, page.c.id)
        query = (select(page.c.id, page.c.number, page.c.created_at, *names,
                        Product.name.label("product_name"), page.c.amount, page.c.term_months,
                        ScoringResult.risk_class, ScoringResult.recommendation, page.c.status)
                 .select_from(page).join(Client, Client.id == page.c.client_id)
                 .join(Product, Product.id == page.c.product_id)
                 .outerjoin(latest, latest.c.application_id == page.c.id)
                 .outerjoin(ScoringResult, ScoringResult.id == latest.c.score_id)
                 .order_by(page.c.created_at, page.c.id))
        rows = db.execute(query).all()
        for a in rows:
            if masked:
                name = (a.name_initial or "") + "***"
            else:
                name = " ".join(p for p in (a.last_name, a.first_name, a.middle_name) if p)
            item = [a.number, a.created_at, name, a.product_name, float(a.amount), a.term_months,
                    a.risk_class, RECOMMENDATIONS[a.recommendation] if a.recommendation is not None else None,
                    STATUSES[a.status]]
            yield ((a.created_at, a.id), item) if include_key else item
        if len(rows) < size:
            break
        last = (rows[-1].created_at, rows[-1].id)
        if remaining is not None:
            remaining -= len(rows)


def _applications(db, start, end, rep, masked, detail_limit, detail_stream, detail_page, detail_after):
    # One grouped SQL query. Ranking supplies exact first encounter order
    # (created_at,id) for tied counts and channel/product displays.
    keys = (Application.status, Application.channel, Application.product_id)
    ranked = (select(*keys, Application.id, Application.created_at, _cents(Application.amount).label("cents"),
                     func.row_number().over(partition_by=keys, order_by=(Application.created_at, Application.id)).label("rn"))
              .where(Application.created_at >= start, Application.created_at <= end).subquery())
    first_when = func.min(ranked.c.created_at).label("first_when")
    first_id = func.min(case((ranked.c.rn == 1, ranked.c.id))).label("first_id")
    groups = (select(ranked.c.status, ranked.c.channel, Product.name, func.count().label("n"),
                     func.sum(ranked.c.cents).label("amount_cents"), first_when, first_id)
              .join(Product, Product.id == ranked.c.product_id)
              .group_by(ranked.c.status, ranked.c.channel, Product.name)
              .order_by(first_when, first_id))
    by_status, by_channel = Counter(), Counter()
    by_product = defaultdict(lambda: [0, 0])
    total, cents = 0, 0
    for s, c, p, n, amount_cents, _, _ in db.execute(groups):
        by_status[s] += n
        by_channel[c] += n
        by_product[p][0] += n
        by_product[p][1] += int(amount_cents)
        total += n
        cents += int(amount_cents)
    rep["summary"] = [("Заявок", total), ("Запрошено, руб.", _rub(cents))]
    cursor = None
    if detail_page:
        batch = list(_application_details(db, start, end, masked, detail_limit + 1, detail_after, include_key=True))
        if len(batch) > detail_limit:
            key = batch[detail_limit - 1][0]
            cursor = {"created_at": key[0].isoformat(), "id": key[1]}
        details = [row for _, row in batch[:detail_limit]]
    else:
        details = _application_details(db, start, end, masked, detail_limit)
    detail = {"title": "Заявки", "headers": ["Номер", "Дата", "Клиент", "Продукт", "Сумма, руб.", "Срок, мес.",
                                               "Класс", "Рекомендация", "Состояние"],
              "rows": details if detail_stream else list(details)}
    if detail_page:
        detail.update(total_rows=total, next_cursor=cursor)
    elif detail_limit is not None and total > detail_limit:
        detail["total_rows"] = total  # explicit PDF truncation, not lost rows
    rep["tables"] = [
        {"title": "По состояниям", "headers": ["Состояние", "Заявок", "Доля, %"],
         "rows": [[STATUSES[s], n, _pct(n, total)] for s, n in sorted(by_status.items(), key=lambda x: -x[1])]},
        {"title": "По каналам", "headers": ["Канал", "Заявок", "Доля, %"],
         "rows": [[CHANNELS.get(c, c), n, _pct(n, total)] for c, n in by_channel.items()]},
        {"title": "По продуктам", "headers": ["Продукт", "Заявок", "Запрошено, руб."],
         "rows": [[p, v[0], _rub(v[1])] for p, v in by_product.items()]}, detail,
    ]
    return rep


def _sqlite_microseconds(field):
    # julianday() loses microseconds near the historical median/rounding boundary.
    return (cast(func.strftime("%s", func.substr(field, 1, 19)), BigInteger) * 1000000
            + cast(func.substr(func.substr(field, 21).op("||")("000000"), 1, 6), BigInteger))


def _decisions(db, start, end, rep, masked):
    final_filter = (Application.decided_at >= start, Application.decided_at <= end, Application.status.in_(_FINAL))
    risk = func.coalesce(func.nullif(ScoringResult.risk_class, ""), "стоп-фактор")
    final_rows = (select(Application.id, Application.status).where(*final_filter)
                  .cte("report_final_applications").prefix_with("MATERIALIZED", dialect="postgresql"))
    latest = _group_latest(final_rows, final_rows.c.id)
    approved_count = func.sum(case((final_rows.c.status != "rejected", 1), else_=0))
    by_class = {c: (n, approved) for c, n, approved in db.execute(
        select(risk, func.count(), approved_count).select_from(final_rows)
        .outerjoin(latest, latest.c.application_id == final_rows.c.id)
        .outerjoin(ScoringResult, ScoringResult.id == latest.c.score_id).group_by(risk))}
    final = sum(v[0] for v in by_class.values())
    approved = sum(v[1] for v in by_class.values())
    label = User.id if masked else User.full_name
    committees = func.sum(case((Decision.outcome == "committee", 1), else_=0))
    different = func.sum(case((and_(Decision.outcome != "committee", Decision.outcome != Decision.recommendation), 1), else_=0))
    by_user = defaultdict(lambda: [0, 0, 0])
    for key, n, diff, cnt in db.execute(select(label, func.count(), different, committees).select_from(Decision)
            .outerjoin(User, User.id == Decision.user_id).where(Decision.created_at >= start, Decision.created_at <= end,
                Decision.outcome.in_(_DECISIONS)).group_by(label)):
        name = (f"Сотрудник #{key}" if masked else key) if key is not None else "?"
        v = by_user[name]
        v[0] += n
        v[1] += diff
        v[2] += cnt
    rep["summary"] = [("Решений по заявкам", final), ("Одобрено", approved), ("Уровень одобрения, %", _pct(approved, final)),
                      ("Передано на кредитный комитет", sum(v[2] for v in by_user.values()))]
    if final:
        since = func.coalesce(Application.registered_at, Application.created_at)
        elapsed = (Application.decided_at - since if db.get_bind().dialect.name == "postgresql"
                   else _sqlite_microseconds(Application.decided_at) - _sqlite_microseconds(since))
        # Preserve *upper* median (not average of the middle two). Compute the
        # selected exact timestamp difference in Python, old rounding unchanged.
        decided_at, started_at = db.execute(select(Application.decided_at, since).where(*final_filter)
            .order_by(elapsed, Application.id).offset(final // 2).limit(1)).one()
        rep["summary"].append(("Медиана времени до решения, ч", round((decided_at - started_at).total_seconds() / 3600, 1)))
    rep["tables"] = [
        {"title": "Уровень одобрения по классам риска", "headers": ["Класс риска", "Решений", "Одобрено", "Доля, %"],
         "rows": [[c, v[0], v[1], _pct(v[1], v[0])] for c, v in sorted(by_class.items())]},
        {"title": "Решения сотрудников", "headers": ["Сотрудник", "Решений", "Отличаются от рекомендации", "Доля отличий, %", "На комитет"],
         "rows": [[u, v[0], v[1], _pct(v[1], v[0] - v[2]), v[2]] for u, v in sorted(by_user.items())]},
    ]
    return rep


def _portfolio(db, start, end, rep, masked):
    cohort = (select(Loan.application_id, Loan.amount, Loan.issued_at, Loan.max_dpd_12m, Loan.outcome_observed_through)
              .join(Application, Application.id == Loan.application_id)
              .where(Loan.issued_at >= start.date(), Loan.issued_at <= end.date())
              .cte("report_issued_loans").prefix_with("MATERIALIZED", dialect="postgresql"))
    latest = _group_latest(cohort, cohort.c.application_id)
    # Same contract as outcomes.known(): complete anniversary window and no
    # observations from a future date; February 29 -> February 28 next year.
    if db.get_bind().dialect.name == "postgresql":
        anniversary = cast(cohort.c.issued_at + literal_column("INTERVAL '1 year'"), Date)
    else:
        anniversary = type_coerce(case((func.strftime("%m-%d", cohort.c.issued_at) == "02-29",
            func.date(cohort.c.issued_at, "start of month", "+1 year", "+27 days")),
            else_=func.date(cohort.c.issued_at, "+1 year")), Date)
    known = and_(cohort.c.outcome_observed_through >= anniversary, cohort.c.outcome_observed_through <= date.today())
    risk = func.coalesce(func.nullif(ScoringResult.risk_class, ""), "—")
    groups = db.execute(select(risk, func.count(), func.sum(_cents(cohort.c.amount)),
        func.sum(case((known, 1), else_=0)), func.sum(case((and_(known, cohort.c.max_dpd_12m >= 90), 1), else_=0)))
        .select_from(cohort).outerjoin(latest, latest.c.application_id == cohort.c.application_id)
        .outerjoin(ScoringResult, ScoringResult.id == latest.c.score_id).group_by(risk)).all()
    n = sum(r[1] for r in groups)
    cents = sum(int(r[2]) for r in groups)
    matured = sum(r[3] for r in groups)
    bad = sum(r[4] for r in groups)
    rep["summary"] = [("Выдано кредитов", n), ("Сумма выдач, руб.", _rub(cents)),
                      ("С подтверждённым окном 12 мес.", matured), ("Просрочка 90+ за 12 мес., %", _pct(bad, matured))]
    rep["tables"] = [{"title": "По классам риска", "headers": ["Класс риска", "Кредитов", "Сумма, руб.",
                                                               "Созревших", "С просрочкой 90+", "Доля 90+, %"],
                      "rows": [[c, count, _rub(amount), mature, b, _pct(b, mature)]
                               for c, count, amount, mature, b in sorted(groups)]}]
    return rep


def _model(db, start, end, rep, masked):
    p_from, p_to = f"{start:%Y-%m}", f"{end:%Y-%m}"
    # Do not fetch scorecard params or persisted research data for unrelated versions.
    reps = db.execute(select(MonitoringReport.period, ScoringModel.version, MonitoringReport.n_scored,
        MonitoringReport.psi, MonitoringReport.n_matured, MonitoringReport.gini, MonitoringReport.gini_ref,
        MonitoringReport.default_rate, MonitoringReport.alerts, MonitoringReport.details)
        .select_from(MonitoringReport).outerjoin(ScoringModel, ScoringModel.id == MonitoringReport.model_id)
        .where(MonitoringReport.period >= p_from, MonitoringReport.period <= p_to)
        .order_by(MonitoringReport.period, MonitoringReport.id))
    pub = db.execute(select(ScoringModel.version, ScoringModel.name, ScoringModel.metrics)
                     .where(ScoringModel.status == "published").limit(1)).first()
    if pub:
        m = pub.metrics or {}
        rep["summary"] = [("Действующая версия", f"{pub.version} — {pub.name}"),
                          ("ROC AUC при проверке", m.get("auc")), ("Gini при проверке", m.get("gini")), ("KS при проверке", m.get("ks"))]
    rep["tables"] = [{"title": "Мониторинг по месяцам", "headers": ["Месяц", "Версия", "Оценено заявок", "PSI пересчёта/исторический",
                                                                    "Статус PSI", "PSI сохранённой PD", "Созревших кредитов", "Gini", "Gini при проверке",
                                                                    "Доля 90+", "Оповещения"],
                      "rows": [[r.period, r.version, r.n_scored, r.psi, stability.report_fields(r)["psi_status"],
                                stability.report_fields(r)["stability"].get("actual", {}).get("value"),
                                r.n_matured, r.gini, r.gini_ref, r.default_rate, "; ".join(r.alerts) or "нет"] for r in reps]}]
    return rep
