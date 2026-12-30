"""Private, aggregate-only comparison on authorised matured bank data; never a decision service."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import re
import sys
import warnings
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import sklearn
from sklearn.compose import ColumnTransformer
from sklearn.exceptions import ConvergenceWarning
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from threadpoolctl import threadpool_limits

from .cluster_bootstrap import paired_cluster_intervals, bootstrap_config

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
from creditdss.scoring import engine, features, metrics, scorecard, stopfactors

TARGET = "90+ days past due within 12 months of issuance"
FEATURES = tuple(features.LABELS)
CARD_FEATURES = tuple(ch["feature"] for ch in scorecard.DEFAULT_SCORECARD["characteristics"])
BOOLEAN = {"citizenship_rf", "bki_found", "bankruptcy", "abs_client", "salary_project",
           "passport_valid", "in_stoplist", "in_rosfin"}
CATEGORICAL = set(features.CHOICES) | BOOLEAN
INT_FEATURES = {"age", "experience_months", "dependents", "term_months", "loans_count",
                "active_loans", "max_dpd", "current_dpd", "dpd30_12m", "inquiries_6m",
                "history_months", "client_since_months", "accounts_count", "bank_loans_count"}
META_COLUMNS = ("application_key", "applicant_key", "decision_at", "issued_at",
                "outcome_observed_through", "label_available_at", "max_dpd_12m")
COLUMNS = (*META_COLUMNS, *FEATURES, *(f"{name}_available_at" for name in FEATURES))
FOLDS = ("train", "dev", "calibration", "test")
MIN_CLASS = 100
MIN_SEG_CLASS = 20
MIN_SEG_N = 100
C_VALUES = (.01, .1, 1., 10.)
RULES = [dict(code=code, description=description, rule=rule, threshold=threshold, active=active)
         for code, description, rule, threshold, active in stopfactors.DEFAULTS]


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def timestamp(value):
    # A date alone or unspecified timezone is inadequate for a point-in-time contract.
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value):
        raise ValueError("UTC timestamps with explicit seconds required")
    return pd.Timestamp(datetime.fromisoformat(value.replace("Z", "+00:00")))


def _metadata(meta):
    if (meta.get("schema_version") != 2 or meta.get("synthetic") is not False
            or meta.get("target_definition") != TARGET or meta.get("population") != "issued_loans"
            or meta.get("source_kind") != "authorized_bank_export"
            or any(meta.get(k) is not True for k in ("lawful_access_confirmed", "research_use_authorized",
                         "pseudonymized", "target_window_verified", "feature_lineage_verified"))
            or any(not isinstance(meta.get(k), str) or not meta[k].strip()
                   for k in ("source_reference", "rights_reference", "provenance_verified_by"))):
        raise ValueError("Real, authorised, pseudonymized 90+/12m issued-loan provenance required")
    lineage = meta.get("feature_lineage")
    if not isinstance(lineage, dict) or set(lineage) != set(FEATURES):
        raise ValueError("Every feature needs source and point-in-time lineage")
    for item in lineage.values():
        if not isinstance(item, dict) or any(not isinstance(item.get(k), str) or not item[k].strip()
            for k in ("source", "definition", "availability_basis")):
            raise ValueError("Incomplete feature lineage")
    return timestamp(meta.get("as_of"))


def _plan(plan):
    if set(plan) != {"schema_version","calibration","windows","bootstrap"} or plan.get("schema_version") != 2 or plan.get("calibration") not in {"platt", "isotonic", "none"}:
        raise ValueError("Explicit predeclared calibration method and bootstrap plan required")
    # JSON's equality permits bool == integer; compare canonical typed JSON.
    if json.dumps(plan["bootstrap"],sort_keys=True) != json.dumps(bootstrap_config(),sort_keys=True):
        raise ValueError("Explicit predeclared bootstrap configuration required")
    windows = plan.get("windows")
    if not isinstance(windows, dict) or set(windows) != set(FOLDS):
        raise ValueError("Four predeclared temporal windows required")
    bounds = {k: (timestamp(windows[k][0]), timestamp(windows[k][1])) for k in FOLDS
              if isinstance(windows[k], list) and len(windows[k]) == 2}
    if set(bounds) != set(FOLDS) or any(a >= b for a,b in bounds.values()):
        raise ValueError("Invalid temporal window")
    for a,b in zip(FOLDS,FOLDS[1:]):
        if bounds[a][1] > bounds[b][0]:
            raise ValueError("Overlapping temporal windows")
        if bounds[a][1] + pd.DateOffset(years=1) > bounds[b][0]:
            raise ValueError("At least one calendar year maturity gap required between folds")
    return bounds


def _feature_value(name, value):
    if not value:
        return None
    if name in BOOLEAN:
        if value not in {"true", "false"}:
            raise ValueError("Invalid boolean")
        return value == "true"
    if name in features.CHOICES:
        if value not in features.CHOICES[name]:
            raise ValueError("Invalid category")
        return value
    number = float(value)
    if not math.isfinite(number) or not 0 <= number <= 1e15:
        raise ValueError("Nonnegative finite feature required")
    if name in INT_FEATURES and not number.is_integer():
        raise ValueError("Integer feature required")
    if name in {"amount", "term_months"} and number <= 0:
        raise ValueError("Amount and term must be positive")
    return int(number) if name in INT_FEATURES else number


def prepare_rows(reader, as_of, bounds):
    """Read only the 40-field contract. Exceptions never print row contents/keys."""
    if reader.fieldnames is None or len(reader.fieldnames) != len(COLUMNS) or set(reader.fieldnames) != set(COLUMNS):
        raise ValueError("Exact pseudonymized header required; extra columns are refused")
    parts = {k: [] for k in FOLDS}
    counts = dict(input_rows=0, outside_windows=0, immature=0, unknown_outcome=0,
                  missing_features=0, missing_label_at_historical_cutoff=0, eligible=0)
    per_fold = {k: dict(in_window=0, immature=0, unknown_outcome=0,
                        missing_features=0, missing_label_at_historical_cutoff=0, eligible=0)
                for k in FOLDS}
    missing_by_feature = dict.fromkeys(FEATURES, 0)
    application_keys = set()
    applicant_fold = {}
    test_cluster_ids = {}
    cutoff = {k: bounds[FOLDS[i+1]][0] if i+1 < len(FOLDS) else as_of
              for i,k in enumerate(FOLDS)}
    for row_number, row in enumerate(reader, 2):
        try:
            if None in row or any(v is None for v in row.values()):
                raise ValueError("Malformed CSV row")
            counts["input_rows"] += 1
            key, applicant = row["application_key"], row["applicant_key"]
            if any(not re.fullmatch(r"[a-f0-9]{64}", k) for k in (key, applicant)) or key in application_keys:
                raise ValueError("Unique application and pseudonymous applicant HMAC-SHA256 keys required")
            application_keys.add(key)
            decision, issued = timestamp(row["decision_at"]), timestamp(row["issued_at"])
            if decision > issued or issued > as_of:
                raise ValueError("Decision/issuance chronology violated")
            # Validate every supplied value and its actual availability; never fill missing values.
            vector = {}
            missing = False
            for name in FEATURES:
                value = _feature_value(name, row[name])
                observed = row[f"{name}_available_at"]
                if observed and timestamp(observed) > decision:
                    raise ValueError("Future feature timestamp")
                if value is not None and not observed:
                    raise ValueError("Missing timestamp for supplied feature")
                if value is None:
                    missing = True
                    missing_by_feature[name] += 1
                vector[name] = value
            observed = timestamp(row["outcome_observed_through"]) if row["outcome_observed_through"] else None
            available = timestamp(row["label_available_at"]) if row["label_available_at"] else None
            if observed is not None and not issued <= observed <= as_of:
                raise ValueError("Outcome observation chronology violated")
            if available is not None and (observed is None or not observed <= available <= as_of):
                raise ValueError("Label availability chronology violated")
            label = row["max_dpd_12m"]
            if label:
                days = int(label)
                if days < 0 or days > 366 or observed is None or available is None:
                    raise ValueError("Invalid or unproven outcome")
            fold = next((k for k,(a,b) in bounds.items() if a <= decision < b), None)
            if fold is None:
                counts["outside_windows"] += 1
                continue
            per_fold[fold]["in_window"] += 1
            # Refuse repeat customers spanning temporal folds, including excluded rows.
            if applicant_fold.setdefault(applicant, fold) != fold:
                raise ValueError("Applicant overlap between temporal windows")
            if observed is None or observed < issued + pd.DateOffset(years=1):
                reason = "immature"
            elif not label:
                reason = "unknown_outcome"
            elif available > cutoff[fold]:
                reason = "missing_label_at_historical_cutoff"
            elif missing:
                reason = "missing_features"
            else:
                reason = "eligible"
                eligible = {**vector, "target": int(days >= 90)}
                if fold == "test":
                    # Retain only a private integer cluster code; never a model feature.
                    eligible["_cluster"] = test_cluster_ids.setdefault(applicant,len(test_cluster_ids))
                parts[fold].append(eligible)
            counts[reason] += 1
            per_fold[fold][reason] += 1
        except (ValueError, TypeError, OverflowError, KeyError) as error:
            # Numeric parsing can embed raw data in exception strings, so no chained errors.
            message = str(error) if str(error) in SAFE_ERRORS else "Malformed or invalid value"
            raise ValueError(f"{message}; CSV row {row_number}") from None
    return {k: pd.DataFrame(v, columns=[*FEATURES, "target", *(["_cluster"] if k == "test" else [])])
            for k,v in parts.items()}, {
        **counts, "per_fold": per_fold, "missing_by_feature_all_input": missing_by_feature}


SAFE_ERRORS = {"Malformed CSV row", "Unique application and pseudonymous applicant HMAC-SHA256 keys required",
               "Decision/issuance chronology violated", "Future feature timestamp",
               "Missing timestamp for supplied feature", "Outcome observation chronology violated",
               "Label availability chronology violated", "Invalid or unproven outcome",
               "Applicant overlap between temporal windows", "UTC timestamps with explicit seconds required"}


def _adequacy(parts):
    for name, part in parts.items():
        bad = int(part.target.sum())
        if min(bad, len(part)-bad) < MIN_CLASS:
            raise ValueError(f"Insufficient mature positive/negative outcomes in {name}; need {MIN_CLASS} each")


def _xy(part, columns):
    return part[list(columns)], part.target.to_numpy(dtype=int)


def _lr(columns, c):
    categorical = [n for n in columns if n in CATEGORICAL]
    numeric = [n for n in columns if n not in CATEGORICAL]
    # Fit scaling/one-hot only on training, never coerce unknown values using test.
    return Pipeline([("transform", ColumnTransformer([
        ("numeric", StandardScaler(), numeric),
        ("category", OneHotEncoder(handle_unknown="ignore"), categorical)])),
        ("model", LogisticRegression(C=c, max_iter=5000, random_state=42))])


def _fit_lr(parts, columns):
    train_x, train_y = _xy(parts["train"], columns)
    dev_x, dev_y = _xy(parts["dev"], columns)
    losses = {}
    for c in C_VALUES:
        model = _lr(columns, c).fit(train_x, train_y)
        p = model.predict_proba(dev_x)[:, 1]
        losses[c] = float(np.mean((p-dev_y)**2))
    selected = min(C_VALUES, key=lambda c: (losses[c], c))
    combined = pd.concat([parts["train"], parts["dev"]], ignore_index=True)
    x,y = _xy(combined, columns)
    return _lr(columns, selected).fit(x,y), {"selected_c": selected, "dev_brier": {str(k):v for k,v in losses.items()}}


def _rank_report(y, scores, probability=False, include_curve=True):
    y = [bool(v) for v in y]
    scores = list(map(float, scores))
    auc = metrics.auc(scores,y)
    result = {"n": len(y), "bad": sum(y), "auc": auc, "gini": metrics.gini(auc),
              "ks": metrics.ks(scores,y), "brier": None, "mean_pd": None,
              "observed_rate": sum(y)/len(y) if y else None, "predicted_observed_ratio":None,
              "calibration_fit": None, "curve": None}
    if probability:
        result.update(brier=metrics.brier(scores,y), mean_pd=float(np.mean(scores)) if scores else None,
                      predicted_observed_ratio=sum(scores)/sum(y) if sum(y) else None,
                      calibration_fit=metrics.calibration_slope(scores,y),
                      curve=metrics.calibration_curve(scores,y) if include_curve else None)
    return result


def _calibrator(raw, y, method, probability):
    if method == "none":
        return None, {"status": "not_requested"}
    if len(np.unique(raw)) < 2:
        return None, {"status": "constant_scores_uncalibrated"}
    def convert(x):
        x = np.asarray(x, dtype=float)
        if probability and method == "platt":
            x = np.clip(x, 1e-12, 1-1e-12)
            x = np.log(x/(1-x))
        return x
    x = convert(raw)
    if method == "isotonic":
        fit = IsotonicRegression(out_of_bounds="clip", increasing=True).fit(x,y)
        return lambda p: fit.predict(convert(p)), {"status": "fitted", "method": method}
    fit = LogisticRegression(C=1e6, max_iter=5000, random_state=42).fit(x.reshape(-1,1),y)
    if fit.coef_[0,0] <= 0:
        return None, {"status":"nonpositive_slope_uncalibrated", "method":method}
    return lambda p: fit.predict_proba(convert(p).reshape(-1,1))[:,1], {"status":"fitted","method":method}


def _segments(part, scores, probability):
    out = {}
    for feature in ("channel", "employment_type"):
        groups = {}
        values = part[feature].to_numpy()
        for value in features.CHOICES[feature]:
            match = values == value
            y = part.target.to_numpy()[match]
            if len(y) < MIN_SEG_N or min(y.sum(), len(y)-y.sum()) < MIN_SEG_CLASS:
                groups[value] = {"status": "suppressed_insufficient_sample"}
            else:
                groups[value] = _rank_report(y, np.asarray(scores)[match], probability, include_curve=False)
        out[feature] = groups
    return out


def _risk_class_diagnostics(y, pds):
    """Fixed default grade thresholds, not a policy approval or eligibility decision."""
    y = np.asarray(y,dtype=int)
    pds = np.asarray(pds,dtype=float)
    classes = {}
    low = 0.
    for name, upper in engine.DEFAULT_CLASSES:
        match = (pds >= low) & (pds < upper) if upper is not None else pds >= low
        target, forecast = y[match], pds[match]
        if len(target) < MIN_SEG_N or min(target.sum(),len(target)-target.sum()) < MIN_SEG_CLASS:
            classes[name] = {"status":"suppressed_insufficient_sample"}
        else:
            ratio = float(forecast.sum()/target.sum())
            classes[name] = {"status":"reported", "n":len(target), "bad":int(target.sum()),
                             "mean_pd":float(forecast.mean()),"observed_rate":float(target.mean()),
                             "predicted_observed_ratio":ratio,
                             "ratio_within_exploratory_band":bool(.8 <= ratio <= 1.25)}
        if upper is not None:
            low = upper
    return {"classes":classes, "thresholds":engine.DEFAULT_CLASSES,
            "cutoff_diagnostics":[metrics.threshold_metrics(list(map(float,pds)),list(map(bool,y)),upper)
                                  for _,upper in engine.DEFAULT_CLASSES if upper is not None],
            "note":"PD threshold diagnostics on issued loans, not realised approval rates or an admission policy"}


def _stress_copy(test):
    """Fixed measurement-resolution perturbation, never fitted or optimized on outcomes."""
    perturbed = test.copy(deep=True)
    for name in ("income_confirmed", "salary_avg", "amount", "monthly_payments", "total_debt",
                 "deposits_balance"):
        perturbed[name] = (perturbed[name] / 1000).round() * 1000
    perturbed["amount"] = perturbed["amount"].clip(lower=1000)
    perturbed["income"] = np.where(perturbed.salary_project & (perturbed.salary_avg > 0),
                                    perturbed.salary_avg, perturbed.income_confirmed)
    perturbed["new_payment"] = [round(features.annuity(a,r,int(t)),2) for a,r,t in
                                 zip(perturbed.amount, perturbed.rate, perturbed.term_months)]
    income = perturbed.income.to_numpy(dtype=float)
    positive = income > 0
    safe_income = np.where(positive,income,1.)
    perturbed["amount_to_income"] = np.where(positive,perturbed.amount/(safe_income*12),99.).round(4)
    perturbed["debt_to_income"] = np.where(positive,perturbed.total_debt/(safe_income*12),99.).round(4)
    perturbed["pdn"] = np.where(positive,(perturbed.monthly_payments+perturbed.new_payment)/safe_income,9.99).round(4)
    return perturbed


def _stress_report(y, raw, altered, probability):
    change = np.abs(np.asarray(raw)-np.asarray(altered))
    return {"scenario":"fixed_measurement_rounding_rub_1000", "n":len(y),
            "mean_absolute_change_in_prediction_or_count":float(change.mean()),
            "p95_absolute_change_in_prediction_or_count":float(np.quantile(change,.95)),
            "perturbed_metrics":_rank_report(y,altered,probability,include_curve=False)}


def evaluate_parts(parts, method, *, return_intervals=False):
    """Internal numerical entry point; no weights or individual predictions leave the function."""
    _adequacy(parts)
    params = scorecard.default_params()
    card = lambda part: np.array([scorecard.pd_from_score(params, scorecard.score(params, row)[0])
                                  for row in part[list(CARD_FEATURES)].to_dict("records")])
    rules = lambda part: np.array([len(stopfactors.check(RULES,row))
                                  for row in part[list(FEATURES)].to_dict("records")])
    with threadpool_limits(limits=1), warnings.catch_warnings():
        warnings.simplefilter("error", ConvergenceWarning)
        model14, selection14 = _fit_lr(parts, CARD_FEATURES)
        model40, selection40 = _fit_lr(parts, FEATURES)
        predictors = {
            "expert_card": (card, True, None),
            "logreg_same_14": (lambda part: model14.predict_proba(_xy(part,CARD_FEATURES)[0])[:,1], True, selection14),
            "logreg_all_40_research": (lambda part: model40.predict_proba(_xy(part,FEATURES)[0])[:,1], True, selection40),
            "stop_factor_count": (rules, False, None),
        }
        # Freeze calibrators using calibration cohort only, then evaluate test exactly once.
        prepared = {}
        for name,(predict, probability, selection) in predictors.items():
            raw_cal = predict(parts["calibration"])
            transform, info = _calibrator(raw_cal, parts["calibration"].target.to_numpy(), method, probability)
            prepared[name] = (predict,probability,selection,transform,info)
        result = {}
        frozen_predictions = {}
        test = parts["test"]
        y = test.target.to_numpy()
        perturbed = _stress_copy(test)
        # Missing values: the shared complete-case contract refuses such rows.
        # Deterministic 10% missing-income scenario reports coverage, not invented PD.
        missing = np.random.default_rng(42).choice(len(test),size=math.ceil(len(test)*.1),replace=False)
        for name,(predict,probability,selection,transform,info) in prepared.items():
            raw = predict(test)
            if return_intervals:
                frozen_predictions[name+"/raw"] = (raw,probability)
            altered = predict(perturbed)
            report = {"selection":selection, "calibration":info,
                      "raw":_rank_report(y,raw,probability),
                      "raw_segments":_segments(test,raw,probability), "calibrated":None,
                      "calibrated_segments":None,
                      "raw_risk_class_diagnostics":_risk_class_diagnostics(y,raw) if probability else None,
                      "calibrated_risk_class_diagnostics":None,
                      "stress":{"raw":_stress_report(y,raw,altered,probability),
                                "calibrated":None,
                                "missing_input":{"n":len(test),"unscorable":len(missing),
                                    "coverage":(len(test)-len(missing))/len(test),
                                    "status":"complete_case_no_imputation"}}}
            if transform is not None:
                pd_values = transform(raw)
                if return_intervals:
                    frozen_predictions[name+"/calibrated"] = (pd_values,True)
                report["calibrated"] = _rank_report(y,pd_values,True)
                report["calibrated_segments"] = _segments(test,pd_values,True)
                report["calibrated_risk_class_diagnostics"] = _risk_class_diagnostics(y,pd_values)
                report["stress"]["calibrated"] = _stress_report(y,pd_values,transform(altered),True)
            result[name] = report
        if return_intervals:
            return result, paired_cluster_intervals(y,test["_cluster"].to_numpy(),frozen_predictions)
    return result


def _private(path):
    resolved = path.resolve()
    if resolved == ROOT or ROOT in resolved.parents:
        raise ValueError("Use a private path outside Git worktree")
    return resolved


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("csv","metadata","plan","output"):
        parser.add_argument("--"+name, type=Path, required=True)
    parser.add_argument("--expected-plan-sha256", required=True)
    parser.add_argument("--confirm-authorized-real-data", action="store_true")
    parser.add_argument("--check-only", action="store_true")
    a = parser.parse_args()
    if not a.confirm_authorized_real_data:
        parser.error("Explicit permission confirmation required before reading input")
    try:
        src,meta_file,plan_file,out = map(_private,(a.csv,a.metadata,a.plan,a.output))
        if out.exists():
            raise ValueError("Output directory must not exist")
        plan_bytes = plan_file.read_bytes()
        meta_bytes = meta_file.read_bytes()
        plan_hash = hashlib.sha256(plan_bytes).hexdigest()
        if plan_hash != a.expected_plan_sha256:
            raise ValueError("Preregistered plan SHA256 mismatch")
        meta = json.loads(meta_bytes)
        plan = json.loads(plan_bytes)
        as_of = _metadata(meta)
        bounds = _plan(plan)
        if bounds["test"][1] + pd.DateOffset(years=1) > as_of:
            raise ValueError("Entire declared test window must reach maturity before as_of")
        source_hash = sha(src)
        if meta.get("csv_sha256") != source_hash:
            raise ValueError("CSV SHA256 mismatch")
        with src.open(encoding="utf-8-sig", newline="") as stream:
            parts,coverage = prepare_rows(csv.DictReader(stream),as_of,bounds)
        if sha(src) != source_hash:
            raise ValueError("Input changed during read")
        report = {"schema_version":2,"research_only":True,"production_eligible":False,
                  "external_provenance": "operator_attested_not_independently_certified",
                  "target":TARGET, "data_sha256":source_hash, "plan_sha256":plan_hash,
                  "metadata_sha256":hashlib.sha256(meta_bytes).hexdigest(), "as_of":as_of.isoformat(), "plan":plan,
                  "versions":{"numpy":np.__version__,"pandas":pd.__version__,"sklearn":sklearn.__version__},
                  "code_sha256":{str(p.relative_to(ROOT)):sha(p) for p in (Path(__file__).resolve(),
                     ROOT/"backend/creditdss/scoring/scorecard.py", ROOT/"backend/creditdss/scoring/stopfactors.py",
                     ROOT/"backend/creditdss/scoring/metrics.py", ROOT/"backend/creditdss/scoring/features.py",
                     ROOT/"backend/creditdss/scoring/engine.py",
                     ROOT/"research/ml/cluster_bootstrap.py")},
                  "coverage":coverage, "models":None, "paired_cluster_bootstrap":None}
        if not a.check_only:
            report["models"], report["paired_cluster_bootstrap"] = evaluate_parts(
                parts,plan["calibration"],return_intervals=True)
        out.mkdir(mode=0o700,parents=False,exist_ok=False)
        (out/"aggregate-report.json").write_text(json.dumps(report,indent=2,ensure_ascii=False,allow_nan=False),encoding="utf-8")
        print("Private aggregate report generated. No model weights, raw rows or decisions exported.")
    except (OSError,ValueError,TypeError,KeyError,ConvergenceWarning) as error:
        # Keep malformed values and source filenames out of logs.
        print(f"Validation/evaluation refused: {error if isinstance(error,ValueError) and not isinstance(error,json.JSONDecodeError) and str(error).startswith(('Real,','Every feature','Incomplete feature','Explicit','Invalid temporal','Overlapping','At least','Insufficient','Use a private','Output directory','Preregistered','Entire declared','CSV SHA256','Input changed','Exact pseudonymized',*SAFE_ERRORS)) else type(error).__name__}",file=sys.stderr)
        raise SystemExit(2) from None


if __name__ == "__main__":
    main()
