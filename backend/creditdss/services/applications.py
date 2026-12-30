"""Жизненный цикл кредитной заявки (ПР 7-8: КонтроллерЗаявок, КонтроллерРешений; раздел 4.5.1 — состояния).

Черновик → Зарегистрирована → Сбор данных → Скоринг → На рассмотрении → Одобрена / Отклонена /
На кредитном комитете → Выдана / Отказ клиента. Из «На рассмотрении» андеррайтер может запросить документы.
"""
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from .. import appsettings, audit
from ..errors import Conflict, DomainError
from ..models import (FINAL_STATUSES, RECOMMENDATIONS, STATUSES, AbsData, Application, BkiRequest, Client, Consent, CreditReport,
                      Decision, Employment, Loan, Notification, Product, ScoringResult, StopListEntry, User,
                      Verification)
from . import financial_terms, integration, scoring_client, history
from .privacy_events import REFUSAL_REASONS
from . import scoring_jobs
from ..scoring.terms import validate_terms

PASSPORT_SERIES = re.compile(r"^\d{4}$")
PASSPORT_NUMBER = re.compile(r"^\d{6}$")


# ---------------------------------------------------------------- черновик и регистрация

def lock_applications(db: Session) -> None:
    # PostgreSQL: сериализуем короткое создание/переназначение черновика и номер документа.
    # SQLite: изменяющие API используют BEGIN IMMEDIATE; триггер с уникальным ключом защищает и прямые записи.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(174932, 1)"))


def next_number(db: Session) -> str:
    year = date.today().year
    prefix = f"КЗ-{year}-"
    last = db.query(func.max(Application.number)).filter(Application.number.like(prefix + "%")).scalar()
    n = int(last.rsplit("-", 1)[1]) + 1 if last else 1
    return f"{prefix}{n:06d}"


def _client(db: Session, c: dict, *, except_application_id: int | None = None) -> Client:
    series, number = str(c["passport_series"]).strip(), str(c["passport_number"]).strip()
    client = db.query(Client).filter_by(passport_series=series, passport_number=number).first()
    fields = {k: c[k] for k in ("last_name", "first_name", "middle_name", "birth_date", "passport_issued",
                                "citizenship", "reg_address", "phone", "email") if k in c}
    for k in ("last_name", "first_name", "middle_name", "citizenship", "reg_address", "phone", "email"):
        if k in fields and isinstance(fields[k], str):
            fields[k] = fields[k].strip()
    if client is None:
        client = Client(passport_series=series, passport_number=number, **fields)
        db.add(client)
        db.flush()
    else:
        q = db.query(Application).filter(Application.client_id == client.id,
                                         Application.status.not_in(FINAL_STATUSES))
        # Редактирование уже существующей заявки того же клиента не создаёт
        # дополнительной активной заявки, в том числе в старой конфликтной группе.
        existing = db.get(Application, except_application_id) if except_application_id is not None else None
        if (existing is None or existing.client_id != client.id) and q.first() is not None:
            raise Conflict("У клиента уже есть незавершённая заявка. Откройте её вместо создания новой.")
        for k, v in fields.items():
            setattr(client, k, v)
    return client


def _check_draft_input(data: dict) -> None:
    c = data["client"]
    if not PASSPORT_SERIES.match(str(c.get("passport_series", "")).strip()) or \
            not PASSPORT_NUMBER.match(str(c.get("passport_number", "")).strip()):
        raise DomainError("Серия паспорта — 4 цифры, номер — 6 цифр")


def create_draft(db: Session, user: User, data: dict) -> Application:
    lock_applications(db)
    _check_draft_input(data)
    client = _client(db, data["client"])
    emp = Employment(client_id=client.id, **data["employment"])
    db.add(emp)
    db.flush()
    app = Application(number=next_number(db), client_id=client.id, employment_id=emp.id, officer_id=user.id,
                      status="draft", **data["application"])
    db.add(app)
    db.flush()
    _set_consents(db, app, data.get("consents") or [])
    history.capture_revision(db, app, user, "draft")
    audit.log(db, user, "Создание заявки", "application", app.number,
              {"сумма": [None, float(app.amount)], "срок": [None, app.term_months]})
    return app


def _set_consents(db: Session, app: Application, consents: list[dict]) -> None:
    kinds = [c.get("kind") for c in consents]
    if len(set(kinds)) != len(kinds):
        raise DomainError("По каждому виду согласия допускается одна действующая запись")
    if any(c["valid_until"] < c["signed_at"] for c in consents):
        raise DomainError("Срок действия согласия не может быть раньше даты подписания")
    db.query(Consent).filter_by(application_id=app.id).delete()
    for c in consents:
        if c.get("kind") not in ("pd", "bki"):
            raise DomainError("Вид согласия: pd (обработка ПДн) или bki (запрос в БКИ)")
        db.add(Consent(application_id=app.id, kind=c["kind"], signed_at=c["signed_at"], valid_until=c["valid_until"]))


def update_draft(db: Session, user: User, app: Application, data: dict, *, expected_revision_id=None) -> Application:
    lock_applications(db)
    db.refresh(app, with_for_update=True)
    if app.status != "draft":
        raise Conflict("Изменять можно только черновик заявки")
    history.assert_revision(db, app, expected_revision_id)
    _check_draft_input(data)
    client = _client(db, data["client"], except_application_id=app.id)
    app.client_id = client.id
    app.employment.client_id = client.id
    changes = audit.diff(app.employment, data["employment"])
    changes.update(audit.diff(app, data["application"]))
    _set_consents(db, app, data.get("consents") or [])
    history.capture_revision(db, app, user, "draft")
    audit.log(db, user, "Изменение черновика заявки", "application", app.number, changes)
    return app


def required_application_details(app: Application) -> list[str]:
    cl, emp = app.client, app.employment
    errors = []
    if cl.passport_issued is None:
        errors.append("не указана дата выдачи паспорта")
    elif not cl.birth_date < cl.passport_issued <= date.today():
        errors.append("неверная дата выдачи паспорта")
    for value, error in (
        (cl.citizenship, "не указано гражданство"),
        (cl.reg_address, "не указан адрес регистрации"),
    ):
        if not (value or "").strip():
            errors.append(error)
    if emp.employment_type == "employee":
        if not (emp.employer or "").strip():
            errors.append("не указан работодатель")
        if not (emp.position or "").strip():
            errors.append("не указана должность")
    return errors


def validate_for_registration(db: Session, app: Application) -> list[str]:
    """С-1: обязательные поля, форматы и диапазоны; С-2: действующие согласия на обработку ПДн и запрос в БКИ."""
    errors = []
    cl, emp, prod = app.client, app.employment, app.product
    for label, v in (("фамилия", cl.last_name), ("имя", cl.first_name)):
        if not (v or "").strip():
            errors.append(f"не указана {label} клиента")
    today = date.today()
    if cl.birth_date is None or not (date(1900, 1, 1) < cl.birth_date < today):
        errors.append("неверная дата рождения")
    elif (today - cl.birth_date).days < 18 * 365:
        errors.append("клиенту нет 18 лет")
    if not PASSPORT_SERIES.match(cl.passport_series or "") or not PASSPORT_NUMBER.match(cl.passport_number or ""):
        errors.append("серия паспорта — 4 цифры, номер — 6 цифр")
    errors.extend(required_application_details(app))
    if not prod.active:
        errors.append(f"продукт «{prod.name}» не действует")
    if not float(prod.min_amount) <= float(app.amount) <= float(prod.max_amount):
        errors.append(f"сумма для продукта «{prod.name}» — от {float(prod.min_amount):,.0f} до "
                      f"{float(prod.max_amount):,.0f} руб.".replace(",", " "))
    if not prod.min_term <= app.term_months <= prod.max_term:
        errors.append(f"срок для продукта «{prod.name}» — от {prod.min_term} до {prod.max_term} мес.")
    if emp.employment_type != "unemployed" and float(emp.income_confirmed or 0) <= 0:
        errors.append("не указан подтверждённый доход")
    if not cl.phone and not cl.email:
        errors.append("нужен телефон или e-mail клиента для уведомления о решении")
    kinds = {c.kind for c in db.query(Consent).filter_by(application_id=app.id).all()
             if c.signed_at <= today <= c.valid_until}
    if "pd" not in kinds:
        errors.append("нет действующего согласия на обработку персональных данных")
    if "bki" not in kinds:
        errors.append("нет действующего согласия на запрос кредитного отчёта в БКИ")
    return errors


def register(db: Session, user: User, app: Application, *, expected_revision_id=None) -> Application:
    db.refresh(app, with_for_update=True)
    if app.status != "draft":
        raise Conflict("Зарегистрировать можно только черновик")
    history.assert_revision(db, app, expected_revision_id)
    db.refresh(app.product, with_for_update=True)
    errors = validate_for_registration(db, app)
    if errors:
        raise DomainError("Заявку нельзя зарегистрировать: " + "; ".join(errors), data={"errors": errors})
    app.status = "registered"
    app.registered_at = datetime.now()
    history.capture_revision(db, app, user, "registered")
    audit.log(db, user, "Регистрация заявки", "application", app.number, {"статус": ["draft", "registered"]})
    db.flush()
    collect(db, app, user)
    return app


# ---------------------------------------------------------------- сбор данных (ПР 5-6, блок A2)

def _subject(app: Application) -> integration.Subject:
    c = app.client
    return integration.Subject(c.last_name, c.first_name, c.middle_name or "", c.birth_date.isoformat(),
                               c.passport_series, c.passport_number)


def collect(db: Session, app: Application, user: User | None = None, manual: bool = False) -> Application:
    """Параллельно: запрос отчёта в БКИ, проверка паспорта и стоп-листов, данные АБС (перекрёсток «И» J1);
    досье формируется, когда получено всё (J2). Если БКИ или АБС недоступны — повтор по расписанию (С-3)."""
    db.refresh(app, with_for_update=True)
    st = appsettings.all_(db)
    if app.status not in ("registered", "collecting"):
        raise Conflict("Сбор данных уже выполнен")
    if manual and app.status == "collecting" and scoring_jobs.retry_failed(db, app, user):
        return app
    prev = app.status
    app.status = "collecting"
    today = date.today()
    valid = {c.kind: c for c in db.query(Consent).filter_by(application_id=app.id).all()
             if c.signed_at <= today <= c.valid_until}
    if not {"pd", "bki"}.issubset(valid):
        req = db.query(BkiRequest).filter_by(application_id=app.id).first()
        if req is None:
            req = BkiRequest(application_id=app.id, attempts=0)
            db.add(req)
        req.status = "failed"
        req.next_attempt_at = None
        req.message = "Истёк срок согласия. Получите действующее согласие или завершите заявку."
        audit.log(db, user, "Сбор данных остановлен: нет действующего согласия", "application", app.number)
        db.flush()
        return app
    subject = _subject(app)
    stoplist = [{"source": e.source, "passport_series": e.passport_series, "passport_number": e.passport_number,
                 "full_name": e.full_name, "birth_date": e.birth_date.isoformat() if e.birth_date else None,
                 "reason": e.reason} for e in db.query(StopListEntry).all()]
    consent = valid["bki"]
    consent_info = {"signed_at": consent.signed_at.isoformat(), "valid_until": consent.valid_until.isoformat()} \
        if consent else {}
    need_bki = db.query(CreditReport).filter_by(application_id=app.id).first() is None
    need_abs = db.query(AbsData).filter_by(application_id=app.id).first() is None

    def run_bki():
        if not need_bki:
            return "skip", None
        try:
            return "ok", integration.bki_report(subject, consent_info, st["bki_mode"], st["bki_url"],
                                                st["bki_demo_failure_rate"])
        except integration.Unavailable as e:
            return "unavailable", "Источник данных временно недоступен"

    def run_abs():
        if not need_abs:
            return "skip", None
        try:
            return "ok", integration.abs_client(subject, st["abs_mode"], st["abs_url"])
        except integration.Unavailable as e:
            return "unavailable", "Источник данных временно недоступен"

    with ThreadPoolExecutor(max_workers=3) as pool:
        f_bki, f_abs = pool.submit(run_bki), pool.submit(run_abs)
        f_ver = pool.submit(integration.verify, subject, stoplist)
        bki_res, abs_res, ver = f_bki.result(), f_abs.result(), f_ver.result()

    db.query(Verification).filter_by(application_id=app.id).delete()
    for check, (passed, msg) in ver.items():
        db.add(Verification(application_id=app.id, check=check, passed=passed, message=msg))

    req = db.query(BkiRequest).filter_by(application_id=app.id).first()
    if req is None:
        req = BkiRequest(application_id=app.id, attempts=0)
        db.add(req)
    if manual:
        req.attempts = 0
    problems = []
    if bki_res[0] == "ok":
        rep = bki_res[1]
        if rep is None:
            db.add(CreditReport(application_id=app.id, found=False, raw={"message": "субъект не найден"}))
            audit.integration(db, "bki.no_history")
        else:
            raw = rep.pop("raw", {})
            db.add(CreditReport(application_id=app.id, found=True, raw=raw, **rep))
            audit.integration(db, "bki.report_received")
    elif bki_res[0] == "unavailable":
        problems.append(bki_res[1])
        audit.integration(db, "bki.unavailable")
    if abs_res[0] == "ok":
        d = abs_res[1]
        raw = d.pop("raw", {})
        db.add(AbsData(application_id=app.id, raw=raw, **d))
        audit.integration(db, "abs.profile_received")
    elif abs_res[0] == "unavailable":
        problems.append(abs_res[1])
        audit.integration(db, "abs.profile_unavailable")

    if problems:
        req.attempts += 1
        if req.attempts >= int(st["bki_retries"]):
            req.status = "failed"
            req.next_attempt_at = None
            req.message = (f"данные не получены после {req.attempts} попыток: " + "; ".join(problems) +
                           ". Повторите запрос вручную")
        else:
            req.status = "pending"
            req.next_attempt_at = datetime.now() + timedelta(minutes=int(st["bki_retry_minutes"]))
            req.message = "; ".join(problems) + f". Повтор в {req.next_attempt_at:%H:%M}"
        if prev != "collecting":
            audit.log(db, user, "Сбор данных: ожидание внешних систем", "application", app.number,
                      {"статус": [prev, "collecting"]})
        return app
    req.status = "ok"
    req.next_attempt_at = None
    req.message = "кредитное досье сформировано"
    audit.log(db, user, "Кредитное досье сформировано", "application", app.number, {"статус": [prev, "scoring"]})
    app.status = "scoring"
    db.flush()
    run_scoring(db, app, user)
    return app


def retry_due(db: Session) -> int:
    """Повторные запросы по расписанию (вызывается планировщиком каждую минуту)."""
    now = datetime.now()
    # Сериализуем повторный запрос с ручным сбором и другими планировщиками.
    due = (db.query(Application).join(BkiRequest, Application.id == BkiRequest.application_id)
           .filter(BkiRequest.status == "pending", BkiRequest.next_attempt_at <= now,
                   Application.status == "collecting").order_by(Application.id)
           .with_for_update(of=Application, skip_locked=True).all())
    count = 0
    for app in due:
        db.refresh(app, with_for_update=True)
        req = db.query(BkiRequest).filter_by(application_id=app.id).populate_existing().first()
        if app.status != "collecting" or req is None or req.status != "pending" or (
                req.next_attempt_at is None or req.next_attempt_at > now):
            continue
        collect(db, app)
        count += 1
    return count


# ---------------------------------------------------------------- скоринг (ПР 5-6, блок A3)

def run_scoring(db: Session, app: Application, user: User | None = None) -> ScoringResult | None:
    revision = history.registered_revision(db, app)
    if revision is None:
        # Legacy workflow: capture CURRENT data in a new revision. Never claim
        # these are the inputs of a historical score or registration.
        revision = history.capture_revision(db, app, user, "review_refresh")
    if scoring_jobs.should_defer():
        scoring_jobs.enqueue(db, app, revision, user)
        return None
    return persist_scoring(db, app, revision, scoring_client.score(db, app.id), user)


def persist_scoring(db: Session, app: Application, revision, res: dict, user: User | None = None) -> ScoringResult:
    """Single result write path for synchronous and leased deferred scoring."""
    sr = ScoringResult(application_id=app.id, application_revision_id=revision.id,
                       evaluation_snapshot=res.get("evaluation_snapshot"), model_id=res.get("model_id"), pd=res["pd"], score=res["score"],
                       risk_class=res["risk_class"], pdn=res["pdn"], stop_factors=res["stop_factors"],
                       factors=res["factors"], features=res["features"], policy_snapshot=res.get("policy_snapshot"),
                       recommendation=res["recommendation"],
                       rec_amount=res["rec_amount"], rec_term=res["rec_term"], rec_rate=res["rec_rate"],
                       fallback=res.get("fallback", False), duration_ms=res.get("duration_ms", 0))
    db.add(sr)
    prev = app.status
    app.status = "review"
    note = " (резервная методика)" if sr.fallback else ""
    audit.log(db, user, f"Скоринг заявки{note}: {RECOMMENDATIONS[sr.recommendation]}", "application", app.number,
              {"статус": [prev, "review"], "PD": [None, sr.pd], "класс": [None, sr.risk_class],
               "ПДН": [None, sr.pdn]})
    db.flush()
    return sr


def latest_scoring(db: Session, app_id: int) -> ScoringResult | None:
    return (db.query(ScoringResult).filter_by(application_id=app_id)
            .order_by(ScoringResult.id.desc()).first())


def rescore(db: Session, user: User, app: Application) -> ScoringResult | None:
    db.refresh(app, with_for_update=True)
    if app.status != "review":
        raise Conflict("Повторная оценка возможна для заявки «На рассмотрении»")
    return run_scoring(db, app, user)


# ---------------------------------------------------------------- решения (ПР 7-8, вариант «Принять решение»)

def _check_terms(db: Session, app: Application, outcome: str, amount, term, rate, *,
                 product_constraints=None) -> None:
    if outcome not in financial_terms.APPROVALS:
        return
    if amount is None or term is None or rate is None:
        raise DomainError("Для одобрения укажите сумму, срок и ставку")
    if product_constraints is None:
        from . import history
        product_constraints = history.product_for(db, app)
    error = validate_terms(product_constraints, amount, term, rate)
    if error:
        raise DomainError(error)


def _require_decision_comment(db: Session, sr: ScoringResult | None, outcome: str, amount, term, rate,
                              comment: str) -> None:
    min_len = int(appsettings.get(db, "comment_min"))
    reasons, proposed = financial_terms.proposed_override(sr, outcome, amount, term, rate)
    if reasons and len(comment) < min_len:
        raise DomainError(f"Решение отличается от рекомендации системы или требует проверки нагрузки: "
                          f"нужен комментарий не короче {min_len} символов (С-11)",
                          data={"override_reasons": reasons, "proposed_terms": proposed,
                                "comment_min": min_len, "policy": financial_terms.POLICY})

def _refusal_code(outcome: str, code: str | None) -> str | None:
    if outcome != "reject":
        if code is not None:
            raise DomainError("Причина отказа допустима только при отказе", 422)
        return None
    # Compatibility for older clients: no human reason inferred from model.
    if code is None:
        return "not_disclosed"
    if code not in REFUSAL_REASONS:
        raise DomainError("Неизвестная причина отказа", 422)
    return code


def decide(db: Session, user: User, app: Application, outcome: str, amount=None, term=None, rate=None,
           comment: str = "", refusal_reason_code: str | None = None, *, reviewed_scoring_id=None) -> Decision:
    """Решение андеррайтера: одобрить, одобрить на изменённых условиях, отказать или запросить документы."""
    db.refresh(app, with_for_update=True)
    if app.status != "review":
        raise Conflict("Решение принимается по заявке в статусе «На рассмотрении»")
    if outcome not in ("approve", "approve_changed", "reject", "docs"):
        raise DomainError("Неизвестное решение")
    refusal_reason_code = _refusal_code(outcome, refusal_reason_code)
    comment = (comment or "").strip()
    sr = history.reviewed_result(db, app, reviewed_scoring_id,
                                 require_revision=outcome in ("approve", "approve_changed"))
    if outcome == "docs":
        if not comment:
            raise DomainError("Укажите, какие документы нужны")
        d = Decision(application_id=app.id, scoring_result_id=sr.id, application_revision_id=sr.application_revision_id,
                 user_id=user.id, stage="underwriter",
                     recommendation=sr.recommendation if sr else "", outcome="docs", comment=comment)
        db.add(d)
        app.status = "docs_required"
        audit.log(db, user, "Запрос дополнительных документов", "application", app.number,
                  {"статус": ["review", "docs_required"], "комментарий": [None, comment]})
        return d
    _check_terms(db, app, outcome, amount, term, rate)
    _require_decision_comment(db, sr, outcome, amount, term, rate, comment)
    over_limit = outcome != "reject" and user.limit_amount is not None and float(amount) > float(user.limit_amount)
    d = Decision(application_id=app.id, scoring_result_id=sr.id, application_revision_id=sr.application_revision_id,
                 user_id=user.id, stage="underwriter",
                 recommendation=sr.recommendation if sr else "", outcome="committee" if over_limit else outcome,
                 amount=amount if outcome != "reject" else None, term_months=term if outcome != "reject" else None,
                 rate=rate if outcome != "reject" else None, comment=comment,
                 refusal_reason_code=refusal_reason_code)
    db.add(d)
    if over_limit:
        # С-12: сумма больше лимита полномочий — заявка уходит на кредитный комитет
        app.status = "committee"
        audit.log(db, user, "Заявка передана на кредитный комитет (сумма сверх лимита полномочий)", "application",
                  app.number, {"статус": ["review", "committee"], "сумма": [None, float(amount)],
                               "лимит": [None, float(user.limit_amount)]})
        return d
    _finish(db, user, app, outcome, d)
    return d


def committee_decide(db: Session, user: User, app: Application, outcome: str, amount=None, term=None, rate=None,
                     comment: str = "", refusal_reason_code: str | None = None, *, reviewed_scoring_id=None) -> Decision:
    db.refresh(app, with_for_update=True)
    if app.status != "committee":
        raise Conflict("Заявка не на кредитном комитете")
    if outcome not in ("approve", "approve_changed", "reject"):
        raise DomainError("Неизвестное решение")
    refusal_reason_code = _refusal_code(outcome, refusal_reason_code)
    comment = (comment or "").strip()
    sr = history.reviewed_result(db, app, reviewed_scoring_id,
                                 require_revision=outcome in ("approve", "approve_changed"))
    _check_terms(db, app, outcome, amount, term, rate)
    _require_decision_comment(db, sr, outcome, amount, term, rate, comment)
    if outcome != "reject" and user.limit_amount is not None and float(amount) > float(user.limit_amount):
        raise DomainError("Сумма превышает и ваш лимит полномочий")
    d = Decision(application_id=app.id, scoring_result_id=sr.id, application_revision_id=sr.application_revision_id,
                 user_id=user.id, stage="committee",
                 recommendation=sr.recommendation if sr else "", outcome=outcome,
                 amount=amount if outcome != "reject" else None, term_months=term if outcome != "reject" else None,
                 rate=rate if outcome != "reject" else None, comment=comment,
                 refusal_reason_code=refusal_reason_code)
    db.add(d)
    _finish(db, user, app, outcome, d)
    return d


def _finish(db: Session, user: User, app: Application, outcome: str, d: Decision) -> None:
    prev = app.status
    app.status = "rejected" if outcome == "reject" else "approved"
    app.decided_at = datetime.now()
    changes = {"статус": [prev, app.status]}
    if outcome == "reject":
        changes["refusal_reason_code"] = [None, d.refusal_reason_code]
    if d.amount is not None:
        changes.update({"сумма": [None, float(d.amount)], "срок": [None, d.term_months], "ставка": [None, d.rate]})
    stage = "Кредитный комитет" if d.stage == "committee" else "Решение андеррайтера"
    audit.log(db, user, f"{stage}: {STATUSES[app.status].lower()}", "application", app.number, changes)
    db.flush()
    notify_client(db, app, d)


def refusal_reasons(db: Session, app_id: int, n: int = 3) -> list[str]:
    """Only final human refusal code. Model explanations are not bank reasons."""
    final = (db.query(Decision).filter_by(application_id=app_id, outcome="reject")
             .order_by(Decision.id.desc()).first())
    if final is None or final.refusal_reason_code not in REFUSAL_REASONS:
        # Legacy decisions did not record a human reason code.
        return []
    return [REFUSAL_REASONS[final.refusal_reason_code]]


def decision_summary(app: Application, sr: ScoringResult | None, decisions: list[Decision]) -> dict:
    """Кратко для списков: кто и как решил и почему — стоп-факторы, комментарий к решению или главные факторы оценки."""
    final = next((d for d in reversed(decisions) if d.outcome in ("approve", "approve_changed", "reject")), None)
    last = decisions[-1] if decisions else None
    if final is not None and final.outcome == "reject":
        # A model prediction or a private comment is not the human decision reason.
        reason = REFUSAL_REASONS.get(final.refusal_reason_code or "", "Причина исторического решения не зафиксирована")
    elif sr is not None and sr.stop_factors:
        reason = "Стоп-фактор: " + "; ".join(s["description"] for s in sr.stop_factors)
    elif final is not None and final.comment:
        reason = final.comment
    elif sr is not None and sr.factors:
        want = "risk_up" if app.status == "rejected" or (sr.recommendation == "reject") else "risk_down"
        top = [f"{x['label']}: {x['bin']}" for x in sr.factors if x.get("effect") == want][:2]
        reason = ("Повышают риск: " if want == "risk_up" else "Снижают риск: ") + "; ".join(top) if top else ""
    else:
        reason = ""
    who = final or last
    return {"decision": who.outcome if who else None, "decided_by": who.user.full_name if who else "",
            "decision_stage": who.stage if who else None, "reason": reason}


def notify_client(db: Session, app: Application, d: Decision) -> Notification:
    cl = app.client
    if app.status == "approved":
        text = (f"Уважаемый(ая) {cl.first_name} {cl.middle_name}! По заявке {app.number} одобрен кредит "
                f"{float(d.amount):,.0f} руб. на {d.term_months} мес. под {d.rate:.2f} % годовых. "
                f"Ждём вас в офисе Банка для оформления договора.").replace(",", " ")
    else:
        reason = REFUSAL_REASONS.get(d.refusal_reason_code or "")
        text = (f"Уважаемый(ая) {cl.first_name} {cl.middle_name}! По заявке {app.number} Банк принял решение "
                f"об отказе в кредите.")
        if reason:
            text += " " + reason
    channel, recipient = ("sms", cl.phone) if cl.phone else ("email", cl.email)
    n = Notification(application_id=app.id, channel=channel, recipient=recipient, text=text, status="simulated")
    db.add(n)
    audit.integration(db, "notify.simulated")
    return n


def return_to_review(db: Session, user: User, app: Application) -> Application:
    """Документы получены — заявка снова на рассмотрении, оценка пересчитывается."""
    db.refresh(app, with_for_update=True)
    if app.status != "docs_required":
        raise Conflict("Заявка не ожидает документов")
    app.status = "review"
    audit.log(db, user, "Документы предоставлены, заявка возвращена на рассмотрение", "application", app.number,
              {"статус": ["docs_required", "review"]})
    run_scoring(db, app, user)
    return app


def issue(db: Session, user: User, app: Application) -> Loan:
    """Кредит выдан: заявка передаётся в АБС для оформления договора (ПР 3, интеграция с АБС)."""
    db.refresh(app, with_for_update=True)
    if app.status != "approved":
        raise Conflict("Выдать можно только одобренную заявку")
    errors = required_application_details(app)
    if errors:
        raise DomainError("Кредит нельзя выдать: " + "; ".join(errors), data={"errors": errors})
    d = (db.query(Decision).filter(Decision.application_id == app.id,
                                   Decision.outcome.in_(("approve", "approve_changed")))
         .order_by(Decision.id.desc()).first())
    if d is None:
        raise Conflict("Нет подтверждённого решения о выдаче")
    revision, sr = history.issuance_evidence(db, app, d)
    _check_terms(db, app, d.outcome, d.amount, d.term_months, d.rate,
                 product_constraints=dict(revision.snapshot["product"]))
    st = appsettings.all_(db)
    payload = {"number": app.number, "client": app.client.full_name, "amount": float(d.amount),
               "term_months": d.term_months, "rate": d.rate}
    operation_id = integration.issue_operation_id(app.number)
    intent = history.prepare_intent(db, app, d, revision, sr, operation_id, payload,
                                    route=(st["abs_mode"], st["abs_url"]))
    # Durable boundary BEFORE side effect: a timeout/rollback must not lose the
    # stable operation id or allow a subsequent refusal for this application.
    db.commit()
    db.refresh(app, with_for_update=True)
    if app.status != "approved":
        raise Conflict("Заявка уже изменена; повторная передача в АБС запрещена")
    st = appsettings.all_(db)
    db.refresh(d)
    db.expire(app, ["client"])
    db.refresh(app.client)
    revision, sr = history.issuance_evidence(db, app, d)
    _check_terms(db, app, d.outcome, d.amount, d.term_months, d.rate,
                 product_constraints=dict(revision.snapshot["product"]))
    # Revalidate the exact payload after releasing and reacquiring the lock.
    payload = {"number": app.number, "client": app.client.full_name, "amount": float(d.amount),
               "term_months": d.term_months, "rate": d.rate}
    intent = history.prepare_intent(db, app, d, revision, sr, operation_id, payload,
                                    route=(st["abs_mode"], st["abs_url"]))
    try:
        contract = integration.abs_send_approved(payload, st["abs_mode"], st["abs_url"], operation_id=intent.operation_id)
    except integration.Unavailable as e:
        audit.integration(db, "abs.issue_failed")
        db.commit()  # preserve failed attempt log, keep immutable intent
        raise DomainError("Не удалось подтвердить передачу заявки в АБС", status=503) from None
    if db.query(Loan.id).filter_by(contract_number=contract).first():
        raise Conflict("Номер договора уже связан с другой заявкой; требуется сверка АБС")
    loan = Loan(application_id=app.id, issuance_intent_id=intent.id, contract_number=contract, issued_at=date.today(), amount=d.amount,
                term_months=d.term_months, rate=d.rate)
    db.add(loan)
    app.status = "issued"
    audit.integration(db, "abs.issue_accepted")
    audit.log(db, user, "Кредит выдан", "application", app.number,
              {"статус": ["approved", "issued"], "договор": [None, contract]})
    return loan


def client_refused(db: Session, user: User, app: Application, comment: str = "") -> Application:
    lock_applications(db)
    db.refresh(app, with_for_update=True)
    if app.status not in ("draft", "registered", "collecting", "docs_required", "review", "committee", "approved", "scoring"):
        raise Conflict("Закрыть по отказу можно только незавершённую заявку")
    if history.pending_issuance(db, app.id) is not None:
        raise Conflict("Операция выдачи уже начата; требуется сверка АБС перед завершением заявки")
    cancelled_job = scoring_jobs.cancel(db, app)
    if app.status == "scoring" and not cancelled_job:
        raise Conflict("Оценка не находится в управляемой очереди; требуется сверка")
    previous = app.status
    app.status = "client_refused"
    req = db.query(BkiRequest).filter_by(application_id=app.id, status="pending").first()
    if req:
        req.status, req.next_attempt_at, req.message = "failed", None, "Заявка закрыта клиентом"
    audit.log(db, user, "Отказ клиента от кредита", "application", app.number,
              {"статус": [previous, "client_refused"], "комментарий": [None, comment]})
    return app


def queue_counts(db: Session) -> dict:
    rows = db.query(Application.status, func.count()).group_by(Application.status).all()
    return {s: n for s, n in rows}


def ensure_product(db: Session, product_id: int) -> Product:
    p = db.get(Product, product_id)
    if p is None:
        raise DomainError("Кредитный продукт не найден")
    return p
