"""New, private, authorized Bondora methodological experiment; not the historical benchmark."""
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
from scipy.optimize import minimize
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import AdaBoostClassifier, HistGradientBoostingClassifier
from sklearn.exceptions import ConvergenceWarning
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, log_loss, roc_auc_score, roc_curve
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from threadpoolctl import threadpool_limits

from .real_models import NUM, CAT, FEATURES, TARGET, WoEEncoder, frame, clipped_logit

ROOT = Path(__file__).resolve().parents[2]
FOLDS = ("train", "weight", "selection", "calibration", "final")
# The entire previously published holdout is reserved from every new fold.
HISTORICAL_HOLDOUT = ("2025-07-01T00:00:00Z", "2025-11-01T00:00:00Z")
# Labels from loans issued later than this could not have completed a full
# 12 months in the 2026-11-04 historical workbook. Still require independent
# stewardship attestation of actual non-use; dates cannot prove non-use.
FRESH_FINAL_FROM = "2025-11-05T00:00:00Z"
TARGET_DEFINITION = "Bondora annual default indicator within 12 calendar months of issuance (not verified DPD90)"
MIN_CLASS = 100
MIN_CLASS_GROUPS = 50
MAX_ROWS = 300_000
SEED = 42
FAMILIES = ("woe_logreg", "logreg", "adaboost", "hist_gradient_boost")
FIXED_COMPARATOR = "logreg"
META = ("application_key","applicant_key","related_group_key","loan_issued_at",
        "outcome_observed_through","label_available_at",TARGET)
COLUMNS = (*META,*FEATURES,*(f"{n}_available_at" for n in FEATURES))


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f,"sha256").hexdigest()


def stamp(value):
    if not isinstance(value,str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z",value):
        raise ValueError("UTC timestamps required")
    return pd.Timestamp(datetime.fromisoformat(value.replace("Z","+00:00")))


def fixed_protocol():
    return {"seed":SEED,"families":list(FAMILIES),"comparator":FIXED_COMPARATOR,
            "family_selection":"selection_log_loss","weight_fit":"simplex_weight_log_loss",
            "calibration":"platt_positive_slope","minimum_class_rows":MIN_CLASS,
            "minimum_class_groups":MIN_CLASS_GROUPS,"maximum_input_rows":MAX_ROWS,
            "historical_excluded_issuance_window":list(HISTORICAL_HOLDOUT),
            "earliest_final_issuance":FRESH_FINAL_FROM,"missing_policy":"exclude_complete_case",
            "temporal_gap_calendar_years":1}


def validate_plan(plan,as_of):
    if (not isinstance(plan,dict) or set(plan)!={"schema_version","protocol","windows"}
            or plan["schema_version"]!=1
            or json.dumps(plan["protocol"],sort_keys=True)!=json.dumps(fixed_protocol(),sort_keys=True)):
        raise ValueError("Explicit predeclared independent protocol required")
    windows=plan["windows"]
    if not isinstance(windows,dict) or set(windows)!=set(FOLDS):
        raise ValueError("Five explicit windows required")
    b={k:(stamp(windows[k][0]),stamp(windows[k][1])) for k in FOLDS
       if isinstance(windows[k],list) and len(windows[k])==2}
    if set(b)!=set(FOLDS) or any(start>=end for start,end in b.values()):
        raise ValueError("Invalid issuance window")
    h0,h1=map(stamp,HISTORICAL_HOLDOUT)
    if any(start<h1 and end>h0 for start,end in b.values()):
        raise ValueError("Historical holdout cannot enter any stage")
    if b["final"][0]<stamp(FRESH_FINAL_FROM):
        raise ValueError("Final window is not fresh")
    for a,z in zip(FOLDS,FOLDS[1:]):
        if b[a][1]+pd.DateOffset(years=1)>b[z][0]:
            raise ValueError("One calendar year maturity gap required between consecutive stages")
    if b["final"][1]+pd.DateOffset(years=1)>as_of:
        raise ValueError("Whole final window must mature before as_of")
    return b


def validate_metadata(m):
    if (not isinstance(m,dict) or m.get("schema_version")!=1 or m.get("synthetic") is not False
            or m.get("source_kind")!="authorized_bondora_enterprise_export"
            or m.get("target_definition")!=TARGET_DEFINITION
            or m.get("population")!="issued_unsecured_consumer_loans"
            or m.get("license_scope")!="internal_ml_research_and_derived_models"
            or any(m.get(k) is not True for k in ("lawful_access_confirmed","written_ml_permission_confirmed",
                 "pseudonymized","stable_borrower_and_related_group_keys_verified","feature_lineage_verified",
                 "complete_outcome_window_verified","independent_final_nonuse_verified"))
            or any(not isinstance(m.get(k),str) or not m[k].strip() for k in
                ("source_reference","source_version","license_reference","verified_by","independent_final_registry_reference"))):
        raise ValueError("Written permission for real authorized Bondora research and independent final required")
    lineage=m.get("feature_lineage")
    if not isinstance(lineage,dict) or set(lineage)!=set(FEATURES):
        raise ValueError("Feature lineage required")
    if any(not isinstance(v,dict) or any(not isinstance(v.get(k),str) or not v[k].strip()
           for k in ("source","definition","availability_basis")) for v in lineage.values()):
        raise ValueError("Feature lineage required")
    return stamp(m.get("as_of"))


def _feature(name,value):
    if value=="":
        return None
    if name=="country":
        if not re.fullmatch(r"[A-Z]{2}",value):
            raise ValueError("Invalid feature")
        return value
    n=float(value)
    if not math.isfinite(n) or not 0<=n<=1e12:
        raise ValueError("Invalid feature")
    if name in ("issued_amount","initial_loan_duration") and n<=0:
        raise ValueError("Invalid feature")
    if name=="initial_loan_duration" and not n.is_integer():
        raise ValueError("Invalid feature")
    return int(n) if name=="initial_loan_duration" else n


def prepare(reader,bounds,as_of):
    if reader.fieldnames is None or len(reader.fieldnames)!=len(COLUMNS) or set(reader.fieldnames)!=set(COLUMNS):
        raise ValueError("Strict pseudonymized extended export header required")
    rows={k:[] for k in FOLDS}
    counts={k:dict(in_window=0,immature=0,unknown=0,late_label=0,incomplete_features=0,eligible=0) for k in FOLDS}
    group_support={k:{0:set(),1:set()} for k in FOLDS}
    applicants={}
    groups={}
    applications=set()
    count=outside=0
    cutoffs={k:bounds[FOLDS[i+1]][0] if i+1<len(FOLDS) else as_of for i,k in enumerate(FOLDS)}
    for index,row in enumerate(reader,2):
        try:
            count+=1
            if count>MAX_ROWS:
                raise ValueError("Predeclared input row limit exceeded")
            if None in row or any(v is None for v in row.values()):
                raise ValueError("Malformed CSV row")
            app,borrower,group=(row[k] for k in META[:3])
            if not all(re.fullmatch(r"[a-f0-9]{64}",v) for v in (app,borrower,group)) or app in applications:
                raise ValueError("Unique application and stable pseudonymous borrower/group keys required")
            applications.add(app)
            issued=stamp(row["loan_issued_at"])
            if issued>as_of:
                raise ValueError("Issuance chronology violation")
            values={}
            for name in FEATURES:
                value=_feature(name,row[name])
                observed=row[f"{name}_available_at"]
                if observed and stamp(observed)>issued:
                    raise ValueError("Post-issuance feature")
                if value is not None and not observed:
                    raise ValueError("Missing feature availability")
                values[name]=value
            observed=stamp(row["outcome_observed_through"]) if row["outcome_observed_through"] else None
            available=stamp(row["label_available_at"]) if row["label_available_at"] else None
            if observed is not None and not issued<=observed<=as_of:
                raise ValueError("Outcome chronology violation")
            if available is not None and (observed is None or not observed<=available<=as_of):
                raise ValueError("Label chronology violation")
            label=row[TARGET]
            if label and (label not in {"0","1"} or observed is None or available is None):
                raise ValueError("Unproven annual indicator")
            fold=next((k for k,(lo,hi) in bounds.items() if lo<=issued<hi),None)
            if fold is None:
                outside+=1
                continue
            counts[fold]["in_window"]+=1
            # Refuse overlaps even on rows excluded by completeness or maturity,
            # and detect changing group mapping within a borrower.
            if applicants.setdefault(borrower,(fold,group))!=(fold,group):
                raise ValueError("Borrower overlap or inconsistent related group")
            if groups.setdefault(group,fold)!=fold:
                raise ValueError("Related group overlap across stages")
            if observed is None or observed<issued+pd.DateOffset(years=1):
                reason="immature"
            elif not label:
                reason="unknown"
            elif available>=cutoffs[fold] and fold!="final":
                reason="late_label"
            elif any(v is None for v in values.values()):
                reason="incomplete_features"
            else:
                reason="eligible"
                outcome=int(label)
                rows[fold].append({**values,TARGET:outcome})
                group_support[fold][outcome].add(group)
            counts[fold][reason]+=1
        except (ValueError,TypeError,OverflowError,KeyError) as err:
            allowed={"Predeclared input row limit exceeded","Malformed CSV row",
                "Unique application and stable pseudonymous borrower/group keys required",
                "Issuance chronology violation","Post-issuance feature","Missing feature availability",
                "Outcome chronology violation","Label chronology violation","Unproven annual indicator",
                "Borrower overlap or inconsistent related group","Related group overlap across stages",
                "Invalid feature","UTC timestamps required"}
            msg=str(err) if str(err) in allowed else "Malformed value"
            raise ValueError(f"{msg}; CSV row {index}") from None
    parts={k:pd.DataFrame(v,columns=[*FEATURES,TARGET]) for k,v in rows.items()}
    supports={}
    for k,p in parts.items():
        events=int(p[TARGET].sum())
        supports[k]=(min(events,len(p)-events)>=MIN_CLASS and
                     all(len(group_support[k][y])>=MIN_CLASS_GROUPS for y in (0,1)))
    # Do not publish direct final issue/class counts or outcomes in check-only coverage.
    # The size of the final issuance window can be inferred from total accounting.
    # Only a coarse readiness flag, no model fit or metric performed.
    coverage={"input_rows":count,"outside_windows":outside,
              "pre_final":{k:counts[k] for k in FOLDS[:-1]},"adequate":supports,
              "final_details":"withheld_before_selection"}
    return parts,coverage


def _build_models():
    def prep():
        return ColumnTransformer([("numeric",StandardScaler(),NUM),
                                  ("category",OneHotEncoder(handle_unknown="ignore",sparse_output=False),CAT)])
    def wrap(est):
        return Pipeline([("preprocess",prep()),("estimator",est)])
    return {"woe_logreg":Pipeline([("woe",WoEEncoder()),("estimator",LogisticRegression(max_iter=1000))]),
            "logreg":wrap(LogisticRegression(max_iter=1000,random_state=SEED)),
            "adaboost":wrap(AdaBoostClassifier(n_estimators=120,learning_rate=.5,random_state=SEED)),
            "hist_gradient_boost":wrap(HistGradientBoostingClassifier(max_iter=100,max_leaf_nodes=15,
                                        l2_regularization=1.,random_state=SEED))}


def _prob(est,x):
    p=np.asarray(est.predict_proba(frame(x))[:,1],dtype=float)
    if p.shape!=(len(x),) or not np.isfinite(p).all() or not np.all((0<=p)&(p<=1)):
        raise ValueError("Invalid model probability")
    return p


def fit_weights(pred,y):
    pred=np.asarray(pred,dtype=float); y=np.asarray(y,dtype=int)
    if pred.ndim!=2 or len(pred)!=len(y) or pred.shape[1]<2 or not np.isfinite(pred).all() or not np.all((0<=pred)&(pred<=1)):
        raise ValueError("Invalid weight cohort predictions")
    n=pred.shape[1]
    result=minimize(lambda w:log_loss(y,np.clip(pred@w,1e-6,1-1e-6),labels=[0,1]),
        np.full(n,1/n),method="SLSQP",bounds=[(0.,1.)]*n,
        constraints=[{"type":"eq","fun":lambda w:w.sum()-1}],options={"maxiter":120,"ftol":1e-10})
    w=np.asarray(result.x)
    if not result.success or not np.isfinite(w).all() or np.any(w < -1e-8) or abs(w.sum()-1)>1e-8:
        raise ValueError("Weight optimization not converged")
    w=np.clip(w,0,1)
    return w/w.sum()


def _calibrate(p,y):
    if len(np.unique(p))<2:
        raise ValueError("Calibration is degenerate")
    c=LogisticRegression(C=1e6,max_iter=1000,random_state=SEED).fit(clipped_logit(p),y)
    if not np.isfinite(c.coef_).all() or c.coef_[0,0]<=0:
        raise ValueError("Calibration slope not strictly positive")
    return lambda v:c.predict_proba(clipped_logit(v))[:,1]


def _metrics(y,p):
    auc=float(roc_auc_score(y,p)); fpr,tpr,_=roc_curve(y,p)
    return {"n":len(y),"events":int(y.sum()),"auc":auc,"gini":2*auc-1,
            "ks":float(np.max(np.abs(tpr-fpr))),"average_precision":float(average_precision_score(y,p)),
            "brier":float(np.mean((p-y)**2)),"log_loss":float(log_loss(y,p,labels=[0,1])),
            "mean_pd":float(p.mean()),"observed_rate":float(y.mean())}


def _experiment(parts):
    """Run only after provenance, time windows and disjointness were verified by CLI."""
    train,weight,selection,calibration,final=(parts[k] for k in FOLDS)
    with threadpool_limits(limits=1),warnings.catch_warnings():
        warnings.simplefilter("error",ConvergenceWarning)
        fitted=_build_models()
        if tuple(fitted)!=FAMILIES:
            raise ValueError("Unexpected model family protocol")
        for model in fitted.values():
            model.fit(frame(train),train[TARGET].to_numpy())
        # Only the weight stage targets enter the convex blend optimization.
        w=fit_weights(np.column_stack([_prob(fitted[n],weight) for n in FAMILIES]),weight[TARGET].to_numpy())
        def predict(name,x):
            if name=="ensemble":
                return np.column_stack([_prob(fitted[n],x) for n in FAMILIES])@w
            return _prob(fitted[name],x)
        candidates=(*FAMILIES,"ensemble")
        losses={name:float(log_loss(selection[TARGET],predict(name,selection),labels=[0,1])) for name in candidates}
        chosen=min(candidates,key=lambda name:(losses[name],name))
        # Fixed comparison only; never inspect all final candidate outcomes.
        evaluated=tuple(dict.fromkeys((chosen,FIXED_COMPARATOR)))
        frozen={name:_calibrate(predict(name,calibration),calibration[TARGET].to_numpy()) for name in evaluated}
        # Only at this point do frozen candidates see the final features or outcomes.
        result={}
        for name in evaluated:
            p=predict(name,final); y=final[TARGET].to_numpy()
            result[name]={"raw":_metrics(y,p),"calibrated":_metrics(y,frozen[name](p))}
    return {"weight_fit_stage":"weight","selection_stage":"selection","calibration_stage":"calibration",
            "selected":chosen,"fixed_comparator":FIXED_COMPARATOR,
            "selection_log_loss":losses,"ensemble_weights":dict(zip(FAMILIES,map(float,w))),
            "final":result,"all_other_final_scores":"not_computed"}


def _private(path):
    p=path.resolve()
    if p==ROOT or ROOT in p.parents:
        raise ValueError("Private path outside checkout required")
    return p


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    for name in ("csv","metadata","plan","output"):
        parser.add_argument("--"+name,type=Path,required=True)
    parser.add_argument("--expected-plan-sha256",required=True)
    parser.add_argument("--confirm-authorized-real-data",action="store_true")
    parser.add_argument("--check-only",action="store_true")
    a=parser.parse_args()
    if not a.confirm_authorized_real_data:
        parser.error("Explicit authorized real data confirmation required")
    try:
        src,mp,pp,out=map(_private,(a.csv,a.metadata,a.plan,a.output))
        if out.exists():
            raise ValueError("Output directory already exists")
        m_bytes,p_bytes=mp.read_bytes(),pp.read_bytes()
        plan_hash=hashlib.sha256(p_bytes).hexdigest()
        if plan_hash!=a.expected_plan_sha256:
            raise ValueError("Preregistered plan hash mismatch")
        meta=json.loads(m_bytes); plan=json.loads(p_bytes)
        as_of=validate_metadata(meta)
        bounds=validate_plan(plan,as_of)
        source_hash=digest(src)
        if source_hash!=meta.get("csv_sha256"):
            raise ValueError("CSV SHA256 mismatch")
        with src.open(encoding="utf-8-sig",newline="") as stream:
            parts,coverage=prepare(csv.DictReader(stream),bounds,as_of)
        if digest(src)!=source_hash:
            raise ValueError("CSV changed during read")
        if not a.check_only and not all(coverage["adequate"].values()):
            raise ValueError("Insufficient independent mature groups/outcomes per stage")
        report={"schema_version":1,"research_only":True,"production_eligible":False,
                "target":TARGET_DEFINITION,"rights":"operator_attested_not_independently_certified",
                "data_sha256":source_hash,"plan_sha256":plan_hash,
                "metadata_sha256":hashlib.sha256(m_bytes).hexdigest(),"plan":plan,"coverage":coverage,
                "versions":{"numpy":np.__version__,"pandas":pd.__version__,"sklearn":sklearn.__version__},
                "code_sha256":{str(p.relative_to(ROOT)):digest(p) for p in (Path(__file__).resolve(),
                     ROOT/"research/ml/real_models.py")},
                "experiment":None}
        if not a.check_only:
            report["experiment"]=_experiment(parts)
        out.mkdir(mode=0o700,parents=False,exist_ok=False)
        (out/"aggregate-report.json").write_text(json.dumps(report,indent=2,allow_nan=False),encoding="utf-8")
        print("Private research report generated; rows, identifiers and model artifacts not exported.")
    except (OSError,ValueError,TypeError,KeyError,ConvergenceWarning) as err:
        # Only known constant messages are safe; parsing exceptions may include raw data.
        safe={"Written permission for real authorized Bondora research and independent final required",
              "Feature lineage required","Explicit predeclared independent protocol required",
              "Five explicit windows required","Invalid issuance window","Historical holdout cannot enter any stage",
              "Final window is not fresh","One calendar year maturity gap required between consecutive stages",
              "Whole final window must mature before as_of","Strict pseudonymized extended export header required",
              "Private path outside checkout required","Output directory already exists",
              "Preregistered plan hash mismatch","CSV SHA256 mismatch","CSV changed during read",
              "Insufficient independent mature groups/outcomes per stage",
              "Weight optimization not converged","Calibration is degenerate","Calibration slope not strictly positive"}
        msg=str(err) if isinstance(err,ValueError) and str(err) in safe else type(err).__name__
        print("Independent research refused: "+msg,file=sys.stderr)
        raise SystemExit(2) from None


if __name__=="__main__":
    main()
