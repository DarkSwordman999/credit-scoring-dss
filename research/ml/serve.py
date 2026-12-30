"""Authenticated ML research API; never emits an approval or a production PD."""
import math,os
from pathlib import Path
from typing import Any
import numpy as np
import pandas as pd
from fastapi import FastAPI,Depends,HTTPException
from pydantic import BaseModel,Field,ConfigDict
from .lifecycle import load_active,drift
from .quality import scores,outcome_curve
from .serving_common import access,ui
from .runtime import install_runtime,read_key

class Batch(BaseModel):
    model_config=ConfigDict(extra="forbid")
    rows:list[dict[str,Any]]=Field(min_length=1,max_length=500)
    explain:bool=False
class RawBki(BaseModel):
    model_config=ConfigDict(extra="forbid")
    contracts:list[dict[str,Any]]=Field(min_length=1,max_length=500)
    explain:bool=False
class Monitor(Batch):
    rows:list[dict[str,Any]]=Field(min_length=1,max_length=2000)
    actual:list[int]|None=None

def validated(rows,artifact):
    cols=artifact["columns"];kind=artifact["domain"];out=[]
    for row in rows:
        if set(row)!=set(cols):raise ValueError("Exact feature names required; no IDs or personal fields")
        f={}
        for c in cols:
            v=row[c]
            if kind=="bondora" and c=="country":
                if not isinstance(v,str) or not v or len(v)>20:raise ValueError("Invalid source country code")
            elif v is None and kind=="bondora":pass
            else:
                try:
                    valid=(not isinstance(v,bool) and isinstance(v,(int,float)) and math.isfinite(v) and v>=0
                           and (kind!="bki" or v<=float(np.finfo(np.float32).max)))
                except OverflowError:
                    valid=False
                if not valid:
                    raise ValueError("Numeric fields must be finite nonnegative numbers within the model range")
            f[c]=v
        if kind=="bondora":
            for k in ("issued_amount","initial_loan_duration"):
                if f[k] is None or f[k]<=0:raise ValueError("Amount and term must be positive")
        out.append(f)
    return pd.DataFrame(out,columns=cols)

def shapley(artifact,row,permutations=16):
    """Baseline-substitution Shapley values of calibrated probability.
    Exact for <=4 features, grouped permutation estimate otherwise. Not causal.
    """
    import itertools
    estimator=getattr(artifact["model"],"estimator",None)
    if artifact["domain"]=="bki" and estimator is not None:
        from catboost import CatBoostClassifier,Pool
        z=None
        if isinstance(estimator,CatBoostClassifier):
            z=np.asarray(estimator.get_feature_importance(Pool(row),type="ShapValues"))[0]
        if z is not None and len(z)==len(row.columns)+1:
            pairs=sorted(zip(row.columns,z[:-1]),key=lambda v:abs(v[1]),reverse=True)
            return {"method":"native TreeSHAP","scale":"uncalibrated raw logit","baseline_logit":float(z[-1]),
                    "raw_logit":float(z.sum()),"source_probability":float(artifact["model"].predict_proba(row)[0,1]),
                    "contributions":[{"feature":k,"logit_delta":float(v)} for k,v in pairs[:10]],
                    "other_contribution":float(sum(v for _,v in pairs[10:])),"causal":False}
    ref=artifact["reference"];cols=[c for c in row.columns if ref[c]["kind"]!="empty"]
    original=row.iloc[0].to_dict();base=original.copy()
    for c in cols:
        st=ref[c];base[c]=st["median"] if st["kind"]=="numeric" else st["mode"]
    # Native LightGBM SHAP is intentionally disabled (CVE-2026-92786).
    # Group wide encoded histories to bound latency/memory and preserve correlated fields.
    groups={}
    if len(cols)>20:
        for c in cols:
            if c.startswith("latest_"):group="latest_contract"
            elif c.startswith("seq_"):group="categorical_sequence_patterns"
            elif c.startswith("pay_recent"):group="recent_payment_codes"
            elif c.startswith("pay_history"):group="historical_payment_codes"
            elif c.startswith(("is_zero","pclose_flag","fclose_flag")):group="contract_flags"
            elif "overdue" in c or any(k in c for k in ("loans5","loans3060","loans6090","loans90","over2limit")):group="delinquency_codes"
            elif "credit_limit" in c or "outstanding" in c or "util" in c:group="credit_balance_codes"
            elif c.startswith("pre_"):group="other_binned_codes"
            elif c.startswith("enc_"):group="contract_category_codes"
            else:group="contract_count"
            groups.setdefault(group,[]).append(c)
    else:groups={c:[c] for c in cols}
    labels=list(groups);rng=np.random.default_rng(42)
    orders=list(itertools.permutations(labels)) if len(cols)<=4 else [list(rng.permutation(labels)) for _ in range(permutations)]
    states=[]
    for order in orders:
        cur=base.copy();states.append(cur.copy())
        for label in order:
            for c in groups[label]:cur[c]=original[c]
            states.append(cur.copy())
    p=artifact["model"].predict_proba(pd.DataFrame(states,columns=row.columns))[:,1]
    chunks=p.reshape(len(orders),len(labels)+1);phi=dict.fromkeys(labels,0.)
    for order,values in zip(orders,chunks):
        for c,v in zip(order,np.diff(values)):phi[c]+=float(v)/len(orders)
    sorted_phi=sorted(phi.items(),key=lambda z:abs(z[1]),reverse=True)
    return {"method":"baseline substitution Shapley, exact permutations" if len(cols)<=4 else "grouped baseline substitution Shapley, 16 seeded permutations",
            "baseline_probability":float(chunks[0,0]),"probability":float(chunks[0,-1]),
            "contributions":[{"feature":k,"probability_delta":v} for k,v in sorted_phi[:10]],
            "other_contribution":sum(v for _,v in sorted_phi[10:]),"causal":False}

def create_app(root:Path,kind:str,key:str,settings=None,loader=None,signature=None):
    if kind not in ("bki","bondora"):raise ValueError("Unknown credit schema")
    check=access(key);app=FastAPI(title="CreditDSS research ML",version="1")
    cache=install_runtime(app,root,"credit-"+kind,key,settings,loader,signature)
    def current():
        try:return cache.get()
        except RuntimeError as e:raise HTTPException(503,"No verified research model; authoritative expert scorer remains available") from e
    @app.get("/",include_in_schema=False)
    def home():return ui("CreditDSS ML — исследование","v1/predict")
    @app.get("/health")
    def health():
        _,m,f=current();return {"status":"ok","fallback_version":f,"research_only":True}
    @app.get("/v1/model",dependencies=[Depends(check)])
    def model():
        _,m,f=current();return {**{k:v for k,v in m.items() if k!="spec"},"fallback_version":f}
    @app.post("/v1/predict",dependencies=[Depends(check)])
    def predict(req:Batch):
        a,m,f=current()
        try:x=validated(req.rows,a)
        except ValueError as e:raise HTTPException(422,str(e)) from e
        p=a["model"].predict_proba(x)[:,1]
        if not np.isfinite(p).all():raise HTTPException(503,"Nonfinite predictions")
        return {"source_probability":p.tolist(),"model_version":m["version"],"fallback_version":f,"research_only":True,
                "business_target_confirmed":False,"decision":None,"explanation":shapley(a,x.iloc[:1]) if req.explain else None}

    @app.post("/v1/bki/raw",dependencies=[Depends(check)])
    def raw_bki(req:RawBki):
        if kind!="bki":raise HTTPException(422,"Not an ODS BKI research model")
        from .bki_data import COLUMNS,EXTRA,schema_kind,aggregate_for_schema
        a,m,f=current();extended,_,_=schema_kind(a["columns"])
        required=set(COLUMNS[1:]+(EXTRA if extended else []));records=[]
        for row in req.contracts:
            if set(row)!=required:raise HTTPException(422,"Exact encoded ODS raw history fields required; no IDs")
            if any(v is not None and (isinstance(v,bool) or not isinstance(v,(int,float)) or not math.isfinite(v) or v<0 or v!=int(v)) for v in row.values()):
                raise HTTPException(422,"Encoded values must be nonnegative integer codes or null")
            if row["rn"] is None:raise HTTPException(422,"Contract order rn required")
            records.append({**row,"id":0})
        if len({r["rn"] for r in records})!=len(records):raise HTTPException(422,"Unique rn required")
        d=pd.DataFrame(records)
        try:
            x,unexpected=aggregate_for_schema(d,a["columns"])
            q=float(a["model"].predict_proba(x)[0,1])
        except ValueError as e:raise HTTPException(422,str(e)) from e
        return {"source_probability":q,"model_version":m["version"],"fallback_version":f,"research_only":True,
                "business_target_confirmed":False,"decision":None,"unrepresented_nonzero_aggregate_columns":len(unexpected),
                "explanation":shapley(a,x) if req.explain else None}
    @app.post("/v1/monitor",dependencies=[Depends(check)])
    def monitor(req:Monitor):
        a,m,f=current()
        try:x=validated(req.rows,a)
        except ValueError as e:raise HTTPException(422,str(e)) from e
        p=a["model"].predict_proba(x)[:,1]
        results={"n":len(x),"model_version":m["version"],"feature_drift":drift(x,a["reference"]),
                 "prediction_drift":drift(pd.DataFrame({"probability":p}),a["probability_ref"]),
                 "warning":"Small batches yield unstable PSI; use >=1000 outcomes per reporting window","research_only":True}
        if req.actual is not None:
            y=np.asarray(req.actual)
            if len(y)!=len(p) or not np.isin(y,[0,1]).all() or len(np.unique(y))!=2:raise HTTPException(422,"Aligned observed outcomes of both classes required")
            results.update(quality=scores(y,p),ranking_curve=outcome_curve(y,p),observed_events=int(y.sum()))
        return results
    return app
def app():
    return create_app(Path(os.environ["ML_REGISTRY"]),os.environ.get("ML_CREDIT_KIND","bki"),read_key())
