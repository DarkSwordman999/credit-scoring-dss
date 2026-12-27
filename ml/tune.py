"""Ordered tuning; final outcomes disjoint from tuning and calibration. Research only."""
import argparse,json,subprocess
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from catboost import CatBoostClassifier
from lightgbm import LGBMClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.pipeline import make_pipeline,Pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.neural_network import MLPClassifier
from .real_models import WoEEncoder,Calibrated,FEATURES,DATE,TARGET,frame
from .real_benchmark import wrap,scores
from .bondora_data import read
from .bki_models import BkiModel
from .lifecycle import reference,drift,atomic_json,sha256,register

SEED=42
def candidates(kind):
    result={}
    if kind=="bki":
        result["logistic"]=lambda:make_pipeline(StandardScaler(),LogisticRegression(C=.2,max_iter=500))
        for depth in (5,7,9):
            result[f"cat_d{depth}"]=lambda depth=depth:CatBoostClassifier(iterations=350,depth=depth,learning_rate=.06,l2_leaf_reg=6,thread_count=4,random_seed=SEED,verbose=False,allow_writing_files=False)
        for leaves in (15,31,63):
            result[f"lgb_leaves{leaves}"]=lambda leaves=leaves:LGBMClassifier(n_estimators=350,learning_rate=.04,num_leaves=leaves,min_child_samples=100,reg_lambda=4,n_jobs=4,verbosity=-1,random_state=SEED)
    else:
        for bins in (5,10,20):
            result[f"woe_{bins}"]=lambda bins=bins:Pipeline([("woe",WoEEncoder(bins=bins)),("estimator",LogisticRegression(C=.5,max_iter=500))])
        result["logistic"]=lambda:wrap(LogisticRegression(C=.2,max_iter=500))
        for depth in (3,5,7):
            result[f"cat_d{depth}"]=lambda depth=depth:CatBoostClassifier(iterations=250,depth=depth,learning_rate=.05,l2_leaf_reg=8,thread_count=4,cat_features=["country"],random_seed=SEED,verbose=False,allow_writing_files=False)
        for alpha in (.005,.05):
            result[f"mlp_{alpha}"]=lambda alpha=alpha:wrap(MLPClassifier(hidden_layer_sizes=(32,16),solver="adam",alpha=alpha,batch_size=512,max_iter=40,random_state=SEED,early_stopping=False))
    return result

def partitions(d,kind,remainder=1):
    if kind=="bki":
        if d.index.duplicated().any() or not (d.index%20==remainder).all():raise ValueError("Expected declared new disjoint sample")
        if not d.flag.isin([0,1]).all():raise ValueError("Unknown outcomes")
        fold=[(d[d.index<lo],d[(d.index>=lo)&(d.index<hi)]) for lo,hi in [(1200000,1500000),(1500000,1800000),(1800000,2250000)]]
        a=d[d.index<2250000];c=d[(d.index>=2250000)&(d.index<2550000)];t=d[d.index>=2550000]
        return fold,a,c,t,[x for x in d.columns if x!="flag"],"flag"
    d=d[d[TARGET].isin([0,1])].copy().sort_values(DATE);d[TARGET]=d[TARGET].astype(int)
    # Strict 12-month maturity gap for each fold; earlier loans have sparse income.
    def span(l,h):return d[(d[DATE]>=l)&(d[DATE]<h)]
    fold=[]
    for lo,hi in [("2024-04-01","2024-06-01"),("2024-06-01","2024-07-01")]:
        end=pd.Timestamp(lo)-pd.DateOffset(years=1)
        fold.append((span("2023-01-01",end),span(lo,hi)))
    # All fitting/calibration outcomes available by final October 2025 issuance.
    return fold,span("2023-01-01","2024-07-01"),span("2024-07-01","2024-10-01"),span("2025-10-01","2025-11-01"),FEATURES,TARGET

def _x(d,kind,cols):return frame(d) if kind=="bondora" else d[cols]
def outcome_curve(y,p):
    """Retro ranking on observed labelled accounts at fixed acceptance rates; no real decisions."""
    y=np.asarray(y,dtype=int);p=np.asarray(p,float)
    order=np.argsort(p,kind="stable")
    result=[]
    for rate in (.5,.7,.9,1.):
        n=max(1,int(len(y)*rate));events=int(y[order[:n]].sum())
        result.append({"acceptance_fraction":n/len(y),"accepted":n,"observed_default_events":events,
                       "observed_default_rate":events/n,"reject_default_events":int(y.sum()-events),
                       "random_expected_events":float(y.mean()*n)})
    return result
def perturbation(model,x,ref):
    p=float(model.predict_proba(x)[0,1]);deltas=[]
    for c,s in ref.items():
        key="median" if s["kind"]=="numeric" else "mode"
        if key not in s:continue
        z=x.copy();z[c]=s[key]
        q=float(model.predict_proba(z)[0,1])
        deltas.append({"feature":c,"delta_probability":p-q})
    return sorted(deltas,key=lambda z:abs(z["delta_probability"]),reverse=True)
def describe(d,target,kind):
    key=d[DATE] if kind=="bondora" else pd.Series(d.index)
    return {"n":len(d),"events":int(d[target].sum()),"first":str(key.min()),"last":str(key.max())}
def run(d,kind,out,source_hash,registry=None,version=None,remainder=1):
    folds,a,c,t,cols,target=partitions(d,kind,remainder);all_candidates=candidates(kind)
    if kind=="bki" and remainder==3:
        all_candidates={k:v for k,v in all_candidates.items() if k in ("logistic","cat_d5","cat_d7","lgb_leaves15")}
        cols=[col for col in cols if a[col].nunique()>1]
    if any(v[target].nunique()!=2 for v in [a,c,t]+[q for z in folds for q in z]):raise ValueError("Need both labels in each fold")
    records={}
    for name,factory in all_candidates.items():
        results=[]
        for tr,va in folds:
            m=factory();m.fit(_x(tr,kind,cols),tr[target])
            q=m.predict_proba(_x(va,kind,cols))[:,1]
            results.append(scores(va[target],q))
        records[name]={"folds":results,"mean_logloss":float(np.mean([r["log_loss"] for r in results])),"mean_auc":float(np.mean([r["auc"] for r in results]))}
        print(kind,name,records[name]["mean_logloss"],records[name]["mean_auc"],flush=True)
    winner=min(records,key=lambda k:records[k]["mean_logloss"])
    fitted={}
    # Compare predeclared baseline and chosen configuration on the same held-out sample.
    base="logistic"
    for name in dict.fromkeys((winner,base)):
        m=all_candidates[name]();m.fit(_x(a,kind,cols),a[target])
        wrapper=Calibrated(m).fit_calibration(c,c[target]) if kind=="bondora" else BkiModel(cols,m).calibrate(c,c[target])
        fitted[name]=wrapper
    model=fitted[winner];x=_x(t,kind,cols);p=model.predict_proba(x)[:,1]
    ref=reference(_x(a,kind,cols))
    probability_ref=reference(pd.DataFrame({"probability":model.predict_proba(_x(c,kind,cols))[:,1]}))
    report={"domain":kind,"source_hash":source_hash,"selected":winner,"selection":"mean fold logloss before final holdout",
      "folds":[{"train":describe(tr,target,kind),"validation":describe(va,target,kind)} for tr,va in folds],
      "final_train":describe(a,target,kind),"calibration":describe(c,target,kind),"test":describe(t,target,kind),
      "candidate_results":records,"test_results":{n:scores(t[target],m.predict_proba(x)[:,1]) for n,m in fitted.items()},
      "constant_test":scores(t[target],np.repeat(float(c[target].mean()),len(t))),"ranking_curve":outcome_curve(t[target],p),
      "drift":drift(x,ref),"prediction_drift":drift(pd.DataFrame({"probability":p}),probability_ref),
      "sample_status":f"new id%20={remainder} disjoint from previous id%10=0" if kind=="bki" else "retrospective October 2025 subset of earlier benchmark, not a pristine holdout"}
    if kind=="bondora":
        report["country_groups"]={}
        for name,group in t.groupby("country"):
            if len(group)>=100 and group[target].nunique()==2:
                report["country_groups"][name]={"n":len(group),**scores(group[target],model.predict_proba(frame(group))[:,1])}
    out.mkdir(parents=True,exist_ok=True)
    artifact={"model":model,"columns":cols,"domain":kind,"reference":ref,"probability_ref":probability_ref,"selected":winner}
    joblib.dump(artifact,out/"model.joblib",compress=3);atomic_json(out/"metrics.json",report)
    manifest={"schema":cols,"domain":"credit-"+kind,"source":"ODS Alfa-Bank BKI 2022" if kind=="bki" else "Bondora annual default workbook",
       "data_sha256":source_hash,"pipeline_config":{"kind":kind,"remainder":remainder,"features":len(cols)},"git_sha":subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),
       "metrics":report["test_results"][winner],"production_eligible":False,
       "limitations":["source target not confirmed 90+/12 months","research only; no approval/decline","no causal/reject inference"],"selection":winner}
    atomic_json(out/"metadata.json",manifest)
    if registry:register(registry,version,out/"model.joblib",manifest)
    print("Selected",winner,report["test_results"][winner],flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--kind",choices=["bki","bondora"],required=True)
    p.add_argument("--input",type=Path,required=True);p.add_argument("--source",type=Path,required=True,help="Original downloaded archive for provenance")
    p.add_argument("--output",type=Path,required=True);p.add_argument("--registry",type=Path);p.add_argument("--version");p.add_argument("--remainder",type=int,choices=[1,3],default=1)
    a=p.parse_args()
    if bool(a.registry)!=bool(a.version):p.error("--registry and --version required together")
    d=pd.read_parquet(a.input) if a.kind=="bki" else read(a.input)
    run(d,a.kind,a.output,sha256(a.source),a.registry,a.version,a.remainder)
if __name__=="__main__":main()
