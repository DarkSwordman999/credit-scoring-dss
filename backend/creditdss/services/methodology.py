"""Версии методики оценки (ПР 7-8, СервисОбучения; С-13, С-14) и мониторинг качества (С-15).

Версия-кандидат создаётся копированием существующей и правится риск-аналитиком (баллы характеристик,
калибровка). Затем она проверяется на истории: заявки, по которым выданы кредиты и прошло 12 месяцев
(«созревшие»), оцениваются баллами кандидата и действующей версии; целевая переменная — просрочка 90+ дней
в течение 12 месяцев. Ухудшение Gini или Brier запрещает утверждение и публикацию.
"""
import copy
import math
from datetime import date, datetime, timedelta

from sqlalchemy.orm import Session

from .. import appsettings, audit
from ..errors import Conflict, DomainError, NotFound
from ..models import Application, AuditLog, Decision, IssuanceIntent, Loan, MonitoringReport, ScoringModel, ScoringResult, User
from ..scoring import metrics, scorecard
from . import outcomes, quality_monitoring, stability

MIN_SAMPLE = 200
MIN_BAD = 10


def get(db: Session, model_id: int) -> ScoringModel:
    m = db.get(ScoringModel, model_id)
    if m is None:
        raise NotFound("Версия методики не найдена")
    return m


def published(db: Session) -> ScoringModel | None:
    return db.query(ScoringModel).filter_by(status="published").order_by(ScoringModel.version.desc()).first()


def create_candidate(db: Session, user: User, source_id: int, name: str = "", comment: str = "") -> ScoringModel:
    src = get(db, source_id)
    version = (db.query(ScoringModel.version).order_by(ScoringModel.version.desc()).first()[0]) + 1
    m = ScoringModel(version=version, name=name or f"{src.name} (версия {version})", algorithm=src.algorithm,
                     status="candidate", params=copy.deepcopy(src.params), metrics={}, comment=comment, created_by=user.id)
    db.add(m)
    db.flush()
    audit.log(db, user, f"Создана версия методики {version} на основе версии {src.version}", "model", version)
    return m


def update_candidate(db: Session, user: User, m: ScoringModel, params: dict | None, name: str | None,
                     comment: str | None) -> ScoringModel:
    if m.status != "candidate":
        raise Conflict("Изменять можно только версию-кандидат")
    changes = {}
    if params is not None:
        errors = scorecard.validate(params)
        if errors:
            raise DomainError("Ошибки в параметрах: " + "; ".join(errors), data={"errors": errors})
        changes["параметры"] = ["…", "изменены"]
        m.params = params
        m.metrics = {}        # после изменения версию нужно проверить заново
    if name is not None and name != m.name:
        changes["название"] = [m.name, name]
        m.name = name
    if comment is not None:
        m.comment = comment
    audit.log(db, user, f"Изменена версия методики {m.version}", "model", m.version, changes)
    return m


def matured_records(db: Session, date_from: date | None = None, date_to: date | None = None,
                   *, as_of: date | None = None):
    """Только подтверждённое полное окно 90+/12м, без неизвестных нулей и поздних признаков."""
    limit = as_of or date.today()
    q = (db.query(Loan, Application, IssuanceIntent, Decision).join(Application, Application.id == Loan.application_id)
         .outerjoin(IssuanceIntent, IssuanceIntent.id == Loan.issuance_intent_id)
         .outerjoin(Decision, Decision.id == IssuanceIntent.decision_id)
         .filter(Loan.outcome_observed_through.isnot(None), Loan.outcome_observed_through <= limit))
    if date_from:
        q = q.filter(Loan.issued_at >= date_from)
    if date_to:
        q = q.filter(Loan.issued_at <= date_to)
    source = [(loan, a, intent, d) for loan, a, intent, d in q.all() if outcomes.known(loan, limit)]
    rows = [(loan, a) for loan, a, _, _ in source]
    linked = {a.id: (loan, intent, d) for loan, a, intent, d in source if loan.issuance_intent_id is not None}
    if not rows:
        return []
    issued = {a.id: loan.issued_at for loan, a in rows}
    decided = {a.id: a.decided_at for _, a in rows}
    ids = list(issued)
    feats = {}
    for chunk in range(0, len(ids), 500):
        part = ids[chunk:chunk + 500]
        for sr in (db.query(ScoringResult).filter(ScoringResult.application_id.in_(part))
                   .order_by(ScoringResult.created_at, ScoringResult.id).all()):
            aid = sr.application_id
            if aid in linked:
                loan, intent, decision = linked[aid]
                # New evidence is exact; never infer a substitute for an invalid link.
                if (intent is not None and decision is not None
                        and intent.application_id == decision.application_id == aid
                        and decision.scoring_result_id == sr.id
                        and decision.application_revision_id == sr.application_revision_id
                        and sr.application_revision_id is not None
                        and decision.outcome in ("approve", "approve_changed")
                        and sr.recommendation == decision.recommendation
                        and sr.created_at <= decision.created_at
                        and decision.created_at.date() <= loan.issued_at):
                    feats[aid] = sr
                continue
            # Legacy retrospective cohort: no FK has been backfilled.
            # Same-day scores cannot be proven to precede issue without a decision timestamp.
            if sr.created_at.date() <= issued[aid] and (
                sr.created_at <= decided[aid] if decided[aid] is not None
                else sr.created_at.date() < issued[aid]
            ):
                feats[aid] = sr
    return [(loan, feats[a.id]) for loan, a in rows
            if a.id in feats and feats[a.id].features]


def matured_sample(db: Session, date_from: date | None = None, date_to: date | None = None,
                   *, as_of: date | None = None):
    return [(sr.features, loan.max_dpd_12m >= 90)
            for loan, sr in matured_records(db, date_from, date_to, as_of=as_of)]


def data_provenance(db: Session) -> str:
    # A recorded demo seed proves contamination; its absence does NOT prove banking provenance.
    demo = db.query(AuditLog.id).filter_by(entity="system", entity_id="demo").first()
    return "demo_or_mixed" if demo else "unverified"


def _calibration_summary(pds, bad, classes):
    n_bad = sum(bad)
    return {
        "n": len(bad),
        "bad": sum(bad),
        "pd_mean": round(sum(pds) / len(pds), 4) if pds else None,
        "default_rate": round(sum(bad) / len(bad), 4) if bad else None,
        "brier": round(metrics.brier(pds, bad), 4) if pds else None,
        "ks": metrics.ks(pds, bad),
        "predicted_observed_ratio": sum(pds) / n_bad if n_bad else None,
        "calibration_fit": metrics.calibration_slope(pds, bad),
        "reliability_curve": metrics.calibration_curve(pds, bad),
        "threshold_metrics": [metrics.threshold_metrics(pds, bad, upper)
                              for _, upper in classes if upper is not None] if pds else [],
        "calibration": metrics.calibration(pds, bad, classes),
        "adequate_sample": len(bad) >= MIN_SAMPLE and sum(bad) >= MIN_BAD and len(bad)-sum(bad) >= MIN_BAD,
    }


def temporal_calibration(params: dict, records: list, classes: list) -> dict:
    """Intercept-only recalibration with a genuinely earlier, already observed training cohort.

    Evaluate on later issued credits; no application-time features or outcomes after cutoff
    may be used for fitting. The fitted parameter is evidence only, not silently published.
    """
    days = sorted({loan.issued_at for loan, _ in records})
    if len(days) < 2:
        return {"status": "insufficient_history"}
    cutoff = days[len(days)*2//3]
    fit = [(loan, sr) for loan, sr in records if loan.issued_at < cutoff and outcomes.known(loan, cutoff)]
    test = [(loan, sr) for loan, sr in records if loan.issued_at >= cutoff]
    def adequate(items):
        bad = sum(loan.max_dpd_12m >= 90 for loan, _ in items)
        return len(items) >= MIN_SAMPLE and bad >= MIN_BAD and len(items)-bad >= MIN_BAD
    result = {"status": "insufficient_history", "cutoff": cutoff.isoformat(),
              "n_fit": len(fit), "n_test": len(test)}
    if not adequate(fit) or not adequate(test):
        return result
    rate = sum(loan.max_dpd_12m >= 90 for loan, _ in fit) / len(fit)
    odds = scorecard.fit_base_odds(params, [scorecard.score(params, sr.features)[0] for _, sr in fit], rate)
    if odds is None or odds <= 0:
        return result
    features = [sr.features for _, sr in test]
    labels = [loan.max_dpd_12m >= 90 for loan, _ in test]
    calibrated = {**params, "base_odds": odds}
    return {**result, "status": "evaluated", "base_odds": odds,
            "before": _calibration_summary(_pds(params, features), labels, classes),
            "after": _calibration_summary(_pds(calibrated, features), labels, classes)}


FINAL_DECISIONS = ("approve", "approve_changed", "reject")


def _decision_summary(decisions):
    comparable = [d for d in decisions if d.recommendation in FINAL_DECISIONS]
    overridden = [d for d in comparable if d.recommendation != d.outcome]
    transitions = {}
    for d in overridden:
        k = d.recommendation + " → " + d.outcome
        transitions[k] = transitions.get(k, 0) + 1
    return {"n_final": len(decisions), "n_comparable": len(comparable),
            "n_override": len(overridden), "rate": round(len(overridden)/len(comparable), 4) if comparable else None,
            "n_commented_override": sum(bool((d.comment or "").strip()) for d in overridden),
            "transitions": transitions}


def override_monitor(db: Session, start: datetime, end: datetime, lo: date, hi: date) -> dict:
    """Categorical overrides only, one latest final decision per application; no PII/individual rankings."""
    decisions = (db.query(Decision).filter(Decision.created_at >= start, Decision.created_at < end,
                                          Decision.outcome.in_(FINAL_DECISIONS))
                 .order_by(Decision.created_at, Decision.id).all())
    final = list({d.application_id: d for d in decisions}.values())
    # Outcome comparison is a distinct, historical issued-credit cohort, not recent decisions.
    as_of = end.date()-timedelta(days=1)
    pairs = (db.query(Loan, Decision).join(Decision, Decision.application_id == Loan.application_id)
             .filter(Loan.issued_at >= lo, Loan.issued_at <= hi, Decision.outcome.in_(FINAL_DECISIONS))
             .order_by(Decision.created_at, Decision.id).all())
    issued = {loan.application_id: (loan, d) for loan, d in pairs
              if d.created_at.date() <= loan.issued_at and outcomes.known(loan, as_of)}
    buckets = {"approved_as_recommended": [0, 0], "approved_despite_reject": [0, 0],
               "approved_other_override": [0, 0]}
    for loan, d in issued.values():
        if d.outcome == "reject" or d.recommendation not in FINAL_DECISIONS:
            continue
        key = ("approved_as_recommended" if d.outcome == d.recommendation else
               "approved_despite_reject" if d.recommendation == "reject" else "approved_other_override")
        buckets[key][0] += 1
        buckets[key][1] += loan.max_dpd_12m >= 90
    return {**_decision_summary(final),
            "issued_outcomes": {k: {"n": n, "bad": bad, "default_rate": round(bad/n, 4) if n else None}
                                for k, (n, bad) in buckets.items()},
            "issued_period": [lo.isoformat(), hi.isoformat()], "as_of": as_of.isoformat(),
            "breakdown": quality_monitoring.override_breakdown(db, final, list(issued.values()))}


def _pds(params: dict, features: list[dict]) -> list[float]:
    return [scorecard.pd_from_score(params, scorecard.score(params, f)[0]) for f in features]


def validate(db: Session, user: User, m: ScoringModel, date_from: date | None, date_to: date | None) -> dict:
    """С-13: метрики ROC AUC, Gini, KS на отложенной выборке созревших кредитов и сравнение с действующей версией."""
    if m.status not in {"candidate", "published"}:
        raise Conflict("Проверка разрешена для кандидата или действующей версии")
    records = matured_records(db, date_from, date_to)
    sample = [(sr.features, loan.max_dpd_12m >= 90) for loan, sr in records]
    bad = [b for _, b in sample]
    if len(sample) < MIN_SAMPLE or sum(bad) < MIN_BAD or len(sample) - sum(bad) < MIN_BAD:
        raise DomainError(f"Недостаточный объём данных: созревших кредитов {len(sample)}, из них с дефолтом "
                          f"{sum(bad)}; нужно не меньше {MIN_SAMPLE} кредитов и {MIN_BAD} исходов каждого класса")
    feats = [f for f, _ in sample]
    cand_pd = _pds(m.params, feats)
    res = {"period": [date_from.isoformat() if date_from else None, date_to.isoformat() if date_to else None],
           "checked_at": datetime.now().isoformat(timespec="seconds"), "outcome_coverage_verified": True,
           **metrics.evaluate(cand_pd, bad)}
    # калибровка: совпадает ли прогнозная PD с фактической долей дефолтов (AUC и Gini этого не показывают)
    res["provenance"] = data_provenance(db)
    res["bank_validation"] = False
    res["temporal_calibration"] = temporal_calibration(m.params, records, appsettings.get(db, "risk_classes"))
    res.update(_calibration_summary(cand_pd, bad, appsettings.get(db, "risk_classes")))
    res["suggested_base_odds"] = scorecard.fit_base_odds(
        m.params, [scorecard.score(m.params, f)[0] for f in feats], res["default_rate"] or 0)
    pub = published(db)
    if pub is not None and pub.id != m.id:
        pub_pd = _pds(pub.params, feats)
        res["published"] = {"version": pub.version, **metrics.evaluate(pub_pd, bad),
                            "brier": round(metrics.brier(pub_pd, bad), 4),
                            "pd_mean": round(sum(pub_pd) / len(pub_pd), 4)}
        # Keep full precision: presentation rounding must not admit a degradation.
        comparison = {"baseline_model_id": pub.id, "baseline_version": pub.version,
                      "candidate_gini": metrics.gini(metrics.auc(cand_pd, bad)),
                      "baseline_gini": metrics.gini(metrics.auc(pub_pd, bad)),
                      "candidate_brier": metrics.brier(cand_pd, bad),
                      "baseline_brier": metrics.brier(pub_pd, bad)}
        res["publication_gate"] = {**comparison, "version": 1,
                                   "blocked_reason": _comparison_failure(comparison)}

    # New versioned baseline; no rounded raw sample or random subsampling.
    # Default reference ends one year ago, before recent scored applications.
    ref_start = datetime.combine(date_from, datetime.min.time()) if date_from else None
    ref_end = datetime.combine((date_to + timedelta(days=1)) if date_to else
                               date.today() - timedelta(days=365) + timedelta(days=1), datetime.min.time())
    res[stability.REFERENCE_KEY] = stability.make_reference(db, m, ref_start, ref_end)
    m.metrics = res
    audit.log(db, user, f"Проверка версии методики {m.version} на истории", "model", m.version,
              {"ROC AUC": [None, res["auc"]], "Gini": [None, res["gini"]], "KS": [None, res["ks"]],
               "выборка": [None, res["n"]]})
    return res


def _comparison_failure(comparison: dict) -> str | None:
    """Compare the same validated cohort, not metrics from another time period."""
    fields = ("candidate_gini", "baseline_gini", "candidate_brier", "baseline_brier")
    for key in fields:
        value = comparison.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            return "Неполная проверка Gini/Brier: публикация запрещена"
        if (key.endswith("gini") and not -1 <= value <= 1) or (key.endswith("brier") and not 0 <= value <= 1):
            return "Некорректные метрики Gini/Brier: публикация запрещена"
    if comparison["candidate_gini"] < comparison["baseline_gini"] - 1e-12:
        return "Gini ниже, чем у действующей версии: публикация запрещена"
    if comparison["candidate_brier"] > comparison["baseline_brier"] + 1e-12:
        return "Brier выше, чем у действующей версии: публикация запрещена"
    return None


def _worse_than_published(db: Session, m: ScoringModel) -> str | None:
    # Old reports cannot prove the strengthened gate. Never infer a pass from missing fields.
    gate = m.metrics.get("publication_gate")
    current = published(db)
    if not isinstance(gate, dict) or gate.get("version") != 1 or current is None:
        return "Нужна новая сравнительная проверка Gini и Brier: публикация запрещена"
    if gate.get("baseline_model_id") != current.id or gate.get("baseline_version") != current.version:
        return "Действующая версия изменилась после проверки: публикация запрещена; проверьте нового кандидата"
    return _comparison_failure(gate)


def submit(db: Session, user: User, m: ScoringModel) -> ScoringModel:
    if m.status != "candidate":
        raise Conflict("На утверждение отправляется версия-кандидат")
    if m.metrics.get("gini") is None or not m.metrics.get("outcome_coverage_verified"):
        raise DomainError("Сначала проверьте версию на истории выданных кредитов")
    worse = _worse_than_published(db, m)
    if worse:
        raise DomainError(worse)
    m.status = "approval"
    audit.log(db, user, f"Версия методики {m.version} отправлена на утверждение", "model", m.version,
              {"статус": ["candidate", "approval"]})
    return m


def approve(db: Session, user: User, m: ScoringModel, ok: bool, comment: str = "") -> ScoringModel:
    if m.status != "approval":
        raise Conflict("Версия не ожидает утверждения")
    if not ok and not (comment or "").strip():
        raise DomainError("Укажите причину отклонения")
    m.status = "approved" if ok else "rejected"
    m.approved_by = user.id
    m.approved_at = datetime.now()
    if comment:
        m.comment = (m.comment + "\n" if m.comment else "") + f"Руководитель: {comment}"
    audit.log(db, user, f"Версия методики {m.version} {'утверждена' if ok else 'отклонена'}", "model", m.version,
              {"статус": ["approval", m.status]})
    return m


def publish(db: Session, user: User, m: ScoringModel) -> ScoringModel:
    """С-14: публикует риск-аналитик после утверждения руководителем; предыдущая версия уходит в архив."""
    if m.status != "approved":
        raise Conflict("Опубликовать можно только утверждённую версию")
    if not m.metrics.get("outcome_coverage_verified"):
        raise DomainError("Ранее выполненная проверка не подтверждает полноту исходов; создайте и проверьте новую версию")
    worse = _worse_than_published(db, m)
    if worse:
        raise DomainError(worse)
    return _make_current(db, user, m, "Публикация")


def rollback(db: Session, user: User, m: ScoringModel) -> ScoringModel:
    """Откат на архивную версию, которая уже была опубликована раньше."""
    if m.status != "archived" or m.published_at is None:
        raise Conflict("Откатиться можно на архивную версию, которая раньше была опубликована")
    return _make_current(db, user, m, "Откат")


def _make_current(db: Session, user: User, m: ScoringModel, what: str) -> ScoringModel:
    if scorecard.validate(m.params):
        raise DomainError("Оценка недоступна: некорректная конфигурация методики")
    prev = published(db)
    if prev is not None:
        prev.status = "archived"
    old = m.status
    m.status = "published"
    m.published_at = datetime.now()
    audit.log(db, user, f"{what} версии методики {m.version}", "model", m.version,
              {"статус": [old, "published"], "действовала": [prev.version if prev else None, m.version]})
    return m


# ---------------------------------------------------------------- мониторинг (С-15)

def _month_bounds(period: str) -> tuple[datetime, datetime]:
    y, mo = map(int, period.split("-"))
    start = datetime(y, mo, 1)
    end = datetime(y + (mo == 12), 1 if mo == 12 else mo + 1, 1)
    return start, end


def monitor(db: Session, period: str, user: User | None = None) -> MonitoringReport:
    """PSI оценок за месяц относительно эталонной выборки версии и Gini на кредитах, созревших к концу месяца."""
    try:
        start, end = _month_bounds(period)
    except ValueError:
        raise DomainError("Период — в формате ГГГГ-ММ")
    m = published(db)
    if m is None:
        raise DomainError("Нет опубликованной версии методики")
    stability_report = stability.comparison(db, m, start, end)
    psi = stability_report["retrospective"]["value"]

    lo, hi = (start - timedelta(days=730)).date(), (end - timedelta(days=366)).date()
    records = matured_records(db, lo, hi, as_of=end.date()-timedelta(days=1))
    sample = [(sr.features, loan.max_dpd_12m >= 90) for loan, sr in records]
    # Compare predictions of the deployed version before issuance (not rescoring).
    actual = [(sr.pd, loan.max_dpd_12m >= 90) for loan, sr in records
              if sr.model_id == m.id and not sr.fallback and sr.pd is not None]
    pd_monitor = _calibration_summary([p for p, _ in actual], [b for _, b in actual],
                                      appsettings.get(db, "risk_classes"))
    pd_monitor["n_matured_total"] = len(records)
    pd_monitor["provenance"] = data_provenance(db)
    pd_monitor["bank_validation"] = False
    overrides = override_monitor(db, start, end, lo, hi)
    pd_monitor["segments"] = quality_monitoring.channel_quality(records, m.id)
    gini = None
    ks = None
    dr = None
    if sample:
        bad = [b for _, b in sample]
        ev = metrics.evaluate(_pds(m.params, [f for f, _ in sample]), bad)
        gini, ks, dr = ev["gini"], ev["ks"], ev["default_rate"]
    gini_ref = m.metrics.get("gini")
    st = appsettings.all_(db)
    alerts = []
    psi_status = stability_report["retrospective"]["status"]
    if psi_status in {"legacy_reference", "incompatible_reference"}:
        alerts.append("PSI недоступен: необходима новая проверка эталона (версия 2)")
    elif psi_status == "overlapping_reference":
        alerts.append("PSI недоступен: периоды мониторинга и эталона пересекаются")
    elif psi_status == "future_reference":
        alerts.append("PSI недоступен: эталон находится позже периода мониторинга")
    elif psi_status == "incomplete_cohort":
        alerts.append("PSI недоступен: часть исходных снимков несовместима с параметрами модели")
    if psi_status == "warning":
        alerts.append(f"PSI {psi:.3f}: предупреждение о сдвиге (0,10–0,25)")
    elif psi_status == "action":
        alerts.append(f"PSI {psi:.3f}: требуется проверка методики (>0,25)")
    if psi is not None and psi > float(st["psi_alert"]) and psi_status != "action":
        alerts.append(f"PSI {psi:.3f} больше порога {float(st['psi_alert']):.2f}: заметно изменился поток заявок")
    actual_psi = stability_report["actual"]
    if actual_psi["status"] in {"warning", "action"}:
        alerts.append(f"PSI сохранённой PD {actual_psi['value']:.3f}: сдвиг потока данной версии")
    if gini is not None and gini_ref and (gini_ref - gini) / gini_ref > float(st["gini_drop_alert"]):
        alerts.append(f"Gini снизился с {gini_ref:.3f} до {gini:.3f} (более чем на "
                      f"{float(st['gini_drop_alert']) * 100:.0f} %): рассмотрите пересмотр методики")
    if pd_monitor["adequate_sample"] and any(c["deviates"] for c in pd_monitor["calibration"]):
        alerts.append("Калибровка PD: наблюдаемая доля 90+ отличается от прогнозной в отдельных классах; нужна проверка")
    if any(row["below_gini_floor"] for row in pd_monitor["segments"]["rows"]):
        alerts.append("Gini отдельного канала ниже исследовательского ориентира 0,50; это не подтверждает снижение во времени")
    # Append: existing reports retain their original reference and method.
    rep = MonitoringReport(period=period, model_id=m.id, n_scored=stability_report["n_scored"], psi=psi, n_matured=len(sample),
                           gini=gini, gini_ref=gini_ref, default_rate=dr, alerts=alerts,
                           details={"matured_issued": [lo.isoformat(), hi.isoformat()], "version": m.version,
                                    "pd_monitor": pd_monitor, "overrides": overrides,
                                    "retrospective_ks": ks, "psi_status": psi_status, "stability": stability_report})
    db.add(rep)
    audit.log(db, user, f"Мониторинг методики за {period}", "model", m.version,
              {"PSI": [None, psi], "Gini": [None, gini], "оповещений": [None, len(alerts)]})
    return rep


def previous_month(today: date | None = None) -> str:
    d = (today or date.today()).replace(day=1) - timedelta(days=1)
    return f"{d.year}-{d.month:02d}"
