"""Research-only group diagnostics on scored, already observed credit outcomes.

One threshold for all groups, fixed using calibration, not chosen on test.
Country is a portfolio cohort, not evidence of protected-group fairness.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import math

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.pipeline import Pipeline

from .bondora_data import read
from .real_models import Calibrated, DATE, TARGET, WoEEncoder, frame

COHORTS = {"train": ("2023-01-01","2024-01-01"),
           "calibration": ("2024-04-01","2024-07-01"),
           "test": ("2025-07-01","2025-11-01")}


def wilson(successes,total):
    if not total:
        return None
    z=1.959963984540054
    p=successes/total
    denominator=1+z*z/total
    middle=(p+z*z/(2*total))/denominator
    half=z*math.sqrt(p*(1-p)/total+z*z/(4*total**2))/denominator
    return [max(0,middle-half),min(1,middle+half)]


def rate(successes,total):
    return {"value": successes/total if total else None, "n": int(total),
            "wilson_95": wilson(successes,total)}


def cohort_metrics(y,p,threshold):
    y=np.asarray(y,dtype=int);p=np.asarray(p,dtype=float);flag=p>=threshold
    tp=int(np.sum(flag & (y==1)));fp=int(np.sum(flag & (y==0)))
    fn=int(np.sum(~flag & (y==1)));tn=int(np.sum(~flag & (y==0)))
    event=tp+fn;nonevent=fp+tn
    return {"n":len(y),"events":event,"non_events":nonevent,"tp":tp,"fp":fp,"fn":fn,"tn":tn,
            "event_rate":rate(event,len(y)),"flag_rate":rate(tp+fp,len(y)),
            "true_positive_rate":rate(tp,event),"false_positive_rate":rate(fp,nonevent),
            "precision":rate(tp,tp+fp),"auc":float(roc_auc_score(y,p)) if event and nonevent else None,
            "average_precision":float(average_precision_score(y,p)) if event and nonevent else None,
            "brier":float(brier_score_loss(y,p)),"mean_probability":float(np.mean(p)),
            "calibration_gap":float(np.mean(p)-np.mean(y))}


def audit(y,p,groups,threshold,min_rows=200,min_class=20):
    y=np.asarray(y);p=np.asarray(p,dtype=float);groups=pd.Series(groups,dtype="string").fillna("__missing__").to_numpy()
    if not len(y) or len(y)!=len(p) or len(y)!=len(groups) or not np.isin(y,[0,1]).all() or not np.isfinite(p).all() or np.any((p<0)|(p>1)) or not 0<=threshold<=1:
        raise ValueError("Invalid binary outcome, probability, group or threshold")
    result={"overall":cohort_metrics(y,p,threshold),"groups":{},"suppressed":0}
    for group in sorted(set(groups)):
        mask=groups==group
        n=int(mask.sum());events=int(y[mask].sum())
        if n<min_rows or min(events,n-events)<min_class:
            result["suppressed"]+=n
            continue
        result["groups"][str(group)]=cohort_metrics(y[mask],p[mask],threshold)
    result["descriptive_gaps"]={}
    for metric in ("flag_rate","true_positive_rate","false_positive_rate","precision"):
        values=[row[metric]["value"] for row in result["groups"].values() if row[metric]["value"] is not None]
        result["descriptive_gaps"][metric+"_max_minus_min"]=max(values)-min(values) if len(values)>=2 else None
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv",type=Path,required=True)
    parser.add_argument("--output",type=Path,required=True)
    args=parser.parse_args()
    d=read(args.csv);splits={}
    for label,(start,end) in COHORTS.items():
        splits[label]=d[d[DATE].between(start,end,inclusive="left")&d[TARGET].isin([0,1])].copy().sort_values(DATE)
        if splits[label][TARGET].nunique()!=2:
            raise ValueError(f"{label} lacks both outcomes")
    a,c,t=(splits[k] for k in ("train","calibration","test"))
    m=Pipeline([("woe",WoEEncoder()),("estimator",LogisticRegression(max_iter=1000))])
    m.fit(frame(a),a[TARGET]);model=Calibrated(m).fit_calibration(c,c[TARGET])
    # Hypothetical 10% high-risk review budget from calibration only, not a lending approval policy.
    calibration_scores=model.predict_proba(c)[:,1]
    threshold=float(np.quantile(calibration_scores,.9))
    test_scores=model.predict_proba(t)[:,1]
    report={"input_sha256":hashlib.sha256(args.csv.read_bytes()).hexdigest(),"cohorts":COHORTS,
            "threshold":threshold,"calibration_flag_rate":float(np.mean(calibration_scores>=threshold)),
            "model":"WoE logistic regression, Platt calibrated", "group":"country",
            "limits":"Descriptive conditional audit of already issued loans, annual-default indicator, not 90+/12m verification; protected attributes absent; no lending approval or evidence of fairness.",
            "audit":audit(t[TARGET],test_scores,t.country,threshold)}
    args.output.write_text(json.dumps(report,indent=2,ensure_ascii=False)+"\n",encoding="utf-8")
    print("test",len(t),"threshold",threshold,"groups",list(report["audit"]["groups"]))


if __name__=="__main__":
    main()
