"""Fresh ODS holdout (id % 10 == 6), numerical-only training and segment calibration."""
import argparse,gc,json
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import log_loss,roc_auc_score
from xgboost import XGBClassifier
from .bki_models import BkiModel
from .quality import scores,outcome_curve
from .lifecycle import atomic_json,sha256,reference
from .real_models import clipped_logit

def rank_features(x,y,n):
    """Train-only point-biserial ranking; bounded temporary arrays."""
    y=np.asarray(y,dtype=np.int8);out=[]
    for start in range(0,x.shape[1],64):
        block=x.iloc[:,start:start+64].to_numpy(dtype=np.float32)
        d=np.abs(block[y==1].mean(axis=0,dtype=np.float64)-block[y==0].mean(axis=0,dtype=np.float64))
        sd=block.std(axis=0,dtype=np.float64)
        out.extend(zip(x.columns[start:start+64],np.divide(d,sd,out=np.zeros_like(d),where=sd>0)))
    return [c for c,s in sorted(out,key=lambda v:(-v[1],v[0]))[:n] if s>0]

def segment(x):
    n=x.n_contracts.to_numpy()
    return np.where(n<=1,"one",np.where(n<=5,"two_to_five","six_plus"))

def fit_calibration(p,y,g,conditional=True):
    global_c=LogisticRegression(C=1e6,max_iter=500).fit(clipped_logit(p),y)
    parts={}
    if conditional:
        for k in np.unique(g):
            take=g==k;z=y[take]
            if len(z)>=500 and min(int(z.sum()),int(len(z)-z.sum()))>=50:
                parts[k]=LogisticRegression(C=5,max_iter=500).fit(clipped_logit(p[take]),z)
    return global_c,parts

def apply_calibration(p,g,cal):
    base,parts=cal;v=base.predict_proba(clipped_logit(p))[:,1]
    for k,m in parts.items():
        take=g==k
        if take.any():v[take]=m.predict_proba(clipped_logit(p[take]))[:,1]
    return v

def mixture_weights(y,p):
    k=p.shape[1]
    fit=minimize(lambda w:log_loss(y,np.clip(p@w,1e-8,1-1e-8)),np.full(k,1/k),
        method="SLSQP",bounds=[(0,1)]*k,constraints=[{"type":"eq","fun":lambda w:w.sum()-1}],
        options={"maxiter":150,"ftol":1e-10})
    if not fit.success:raise ValueError("Blend optimizer failed")
    w=np.maximum(0,fit.x);return w/w.sum()

def fixed_models(cols,rank):
    # Models selected with no access to the holdout; support hardware-friendly numerical dependencies only.
    specs={
        "xgb_full5":(cols,dict(n_estimators=300,max_depth=5,learning_rate=.06,min_child_weight=15,colsample_bytree=.8)),
        "xgb_rank7":(rank[:600],dict(n_estimators=360,max_depth=7,learning_rate=.045,min_child_weight=25,colsample_bytree=.8)),
        "xgb_rank4":(rank[:350],dict(n_estimators=400,max_depth=4,learning_rate=.05,min_child_weight=20,colsample_bytree=.9)),
    }
    return {k:BkiModel(c,XGBClassifier(**params,subsample=.9,reg_lambda=10,tree_method="hist",max_bin=63,n_jobs=4,
                                       random_state=42,eval_metric="logloss")) for k,(c,params) in specs.items()}

def calibrated_results(y,p,g):
    result={}
    for k in np.unique(g):
        take=g==k
        if take.sum()>=100 and len(np.unique(y[take]))==2:result[k]={"n":int(take.sum()),"events":int(y[take].sum()),**scores(y[take],p[take])}
    return result

def predict_research(artifact,frame):
    """Derived, de-identified ODS aggregate rows only. Never an underwriting decision."""
    if artifact.get("research_only") is not True or set(frame)!=set(artifact["columns"]):
        raise ValueError("Exact research feature schema required")
    x=frame[artifact["columns"]]
    if not np.isfinite(x.to_numpy()).all() or (x.to_numpy()<0).any():raise ValueError("Invalid encoded feature")
    name=artifact["selected"];models=artifact["models"]
    if name=="blend":p=np.column_stack([m.raw(x) for m in models.values()])@artifact["weights"]
    else:p=models[name].raw(x)
    return apply_calibration(p,segment(x),artifact["calibrators"][name])


def run(path,source,prior_pred,output):
    d=pd.read_parquet(path).sort_index()
    if len(d)!=300000 or d.index.duplicated().any() or not (d.index%10==6).all() or not d.flag.isin([0,1]).all():raise ValueError("Expected new residue 6")
    ids=d.index.to_numpy(copy=True);y=d.flag.to_numpy(copy=True).astype(int);idx=lambda n:int(np.searchsorted(ids,n))
    e1,e2,e3,e4=map(idx,(1500000,1800000,2250000,2550000))
    cols=[c for c in d.columns if c!="flag" and d[c].iloc[:e1].nunique()>1]
    x=d[cols].to_numpy(dtype=np.float32,copy=False);del d;gc.collect()
    view=lambda a,b:pd.DataFrame(x[a:b],columns=cols,copy=False)
    rank=rank_features(view(0,e1),y[:e1],800)
    methods=fixed_models(cols,rank);names=list(methods);v1=[];v2=[]
    validation={}
    for name,m in methods.items():
        m.estimator.fit(view(0,e1)[m.columns],y[:e1])
        a=m.raw(view(e1,e2));b=m.raw(view(e2,e3));v1.append(a);v2.append(b)
        validation[name]=scores(y[e2:e3],b)
        print(name,validation[name],flush=True)
    w=mixture_weights(y[e1:e2],np.column_stack(v1))
    validation["blend"]=scores(y[e2:e3],np.column_stack(v2)@w)
    selected=max(validation,key=lambda k:validation[k]["auc"])
    print("Selected before test",selected,validation["blend"],w,flush=True)
    del methods,v1,v2;gc.collect()
    # Freeze rank from first training window; fit models on all development rows.
    models=fixed_models(cols,rank);cal=view(e3,e4);test=view(e4,len(ids));tr=view(0,e3)
    cal_raw=[];test_raw=[]
    for name,m in models.items():
        m.estimator.fit(tr[m.columns],y[:e3]);cal_raw.append(m.raw(cal));test_raw.append(m.raw(test));print("refit",name,flush=True)
    cand_cal=dict(zip(names,cal_raw));cand_test=dict(zip(names,test_raw))
    cand_cal["blend"]=np.column_stack(cal_raw)@w;cand_test["blend"]=np.column_stack(test_raw)@w
    g=segment(cal);gt=segment(test);yc=y[e3:e4];yt=y[e4:];cut=len(yc)*2//3
    cals={};results={};modes={};mode_metrics={}
    for name,p in cand_cal.items():
        # Compare global to segment-specific shrinkage on a later calibration subset.
        comp={}
        for mode in ("global","segment"):
            c=fit_calibration(p[:cut],yc[:cut],g[:cut],mode=="segment")
            comp[mode]=scores(yc[cut:],apply_calibration(p[cut:],g[cut:],c))
        mode=min(comp,key=lambda k:comp[k]["log_loss"]);modes[name]=mode;mode_metrics[name]=comp
        cals[name]=fit_calibration(p,yc,g,mode=="segment")
        results[name]=scores(yt,apply_calibration(cand_test[name],gt,cals[name]))
    p=apply_calibration(cand_test[selected],gt,cals[selected])
    old=np.load(prior_pred,allow_pickle=False)
    if old.shape!=(len(yt),2) or not np.array_equal(old[:,0],ids[e4:]):raise ValueError("Frozen comparison IDs differ")
    oldp=old[:,1];results["frozen_stage7"]=scores(yt,oldp)
    rng=np.random.default_rng(42);groups=[np.where(yt==i)[0] for i in [0,1]];delta=[]
    for _ in range(150):
        take=np.concatenate([rng.choice(g,size=len(g),replace=True) for g in groups])
        delta.append(roc_auc_score(yt[take],p[take])-roc_auc_score(yt[take],oldp[take]))
    report={"description":"real ODS disjoint residue 6; training-only feature ranking; temporal ID-order proxy; selection by validation AUC; no 90+/12m target claim",
        "source_sha256":sha256(source),"frozen_prediction_sha256":sha256(prior_pred),"sample":{"applications":len(y),"features":len(cols),"train":e3,"calibration":e4-e3,"test":len(yt),"events":int(yt.sum())},
        "validation":validation,"selected":selected,"weights":dict(zip(names,w.tolist())),"calibration_modes":modes,"calibration_validation":mode_metrics,
        "test":results,"paired_auc_delta_ci95":np.quantile(delta,[.025,.975]).tolist(),
        "segments_candidate":calibrated_results(yt,p,gt),"segments_frozen":calibrated_results(yt,oldp,gt),"ranking_curve":outcome_curve(yt,p),
        "limitations":["ODS flag horizon not verified","ID order not proven calendar time","no bank production validation","research only"]}
    output.mkdir(parents=True,exist_ok=False);atomic_json(output/"metrics.json",report)
    joblib.dump({"models":models,"weights":w,"calibrators":cals,"selected":selected,"columns":cols,"features_rank":rank,"research_only":True},output/"model.joblib",compress=3)
    print("FINAL",report,flush=True)
def main():
    p=argparse.ArgumentParser(description=__doc__)
    for n in ("parquet","source","prior-pred","output"):p.add_argument("--"+n,type=Path,required=True)
    a=p.parse_args();run(a.parquet,a.source,a.prior_pred,a.output)
if __name__=="__main__":main()
