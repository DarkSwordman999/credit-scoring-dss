"""Larger independent ODS sample, expanded recent-contract features and untouched test.
All codes remain categorical counts; no 90+/12m target claim.
"""
import argparse,gc,json,subprocess
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from lightgbm import LGBMClassifier
from xgboost import XGBClassifier
from .bki_models import BkiModel
from .real_benchmark import scores
from .tune import outcome_curve
from .lifecycle import reference,drift,atomic_json,sha256,register,promote

def candidates():
    return {
     "lgb15_350":lambda:LGBMClassifier(n_estimators=350,num_leaves=15,learning_rate=.04,min_child_samples=100,reg_lambda=4,max_bin=63,force_col_wise=True,n_jobs=4,verbosity=-1,random_state=42),
     "lgb31_500":lambda:LGBMClassifier(n_estimators=500,num_leaves=31,learning_rate=.035,min_child_samples=120,reg_lambda=8,max_bin=63,force_col_wise=True,n_jobs=4,verbosity=-1,random_state=42),
     "lgb63_500":lambda:LGBMClassifier(n_estimators=500,num_leaves=63,learning_rate=.035,min_child_samples=150,reg_lambda=12,max_bin=63,force_col_wise=True,n_jobs=4,verbosity=-1,random_state=42),
     "xgb5_350":lambda:XGBClassifier(n_estimators=350,max_depth=5,learning_rate=.05,subsample=.9,colsample_bytree=.8,reg_lambda=8,min_child_weight=15,tree_method="hist",max_bin=63,n_jobs=4,random_state=42,eval_metric="logloss"),
    }
def run(path,source,out,registry,prior):
    d=pd.read_parquet(path).sort_index()
    if len(d)!=300000 or d.index.duplicated().any() or not (d.index%10==2).all() or not d.flag.isin([0,1]).all():raise ValueError("Expected new id%10=2 cohort")
    ids=d.index.to_numpy(copy=True);labels=d.flag.to_numpy(copy=True)
    split=lambda k:int(np.searchsorted(ids,k))
    end_train=split(2250000);end_cal=split(2550000)
    all_features=[c for c in d.columns if c!="flag"]
    cols=[c for c in all_features if d[c].iloc[:end_train].nunique()>1]
    raw_feature_count=len(all_features)
    # Keep one float32 matrix in memory; no copies of all expanding windows.
    old=joblib.load(prior)["model"];missing=set(old.columns)-set(d.columns)
    if any("_code_" not in k for k in missing):raise ValueError("Missing prior noncategorical feature")
    old_test=d.iloc[end_cal:].reindex(columns=old.columns,fill_value=0).copy()
    x=d[cols].to_numpy(dtype=np.float32,copy=False);del d;gc.collect()
    view=lambda start,end:pd.DataFrame(x[start:end],columns=cols,copy=False)
    fold_specs=[(1500000,1800000),(1800000,2250000)]
    metrics={}
    for name,make in candidates().items():
        mfold=[]
        for lo,hi in fold_specs:
            ia,iv=split(lo),split(hi)
            m=make();m.fit(view(0,ia),labels[:ia]);mfold.append(scores(labels[ia:iv],m.predict_proba(view(ia,iv))[:,1]))
            del m;gc.collect()
        metrics[name]={"folds":mfold,"mean_logloss":float(np.mean([m["log_loss"] for m in mfold])),"mean_auc":float(np.mean([m["auc"] for m in mfold]))}
        print(name,metrics[name]["mean_logloss"],metrics[name]["mean_auc"],flush=True)
    order=sorted(metrics,key=lambda n:metrics[n]["mean_logloss"]);winner,second=order[:2]
    a=view(0,end_train);c=view(end_train,end_cal);t=view(end_cal,len(ids));y=labels[end_cal:]
    ref=reference(a);out.mkdir(parents=True,exist_ok=False)
    test_results={};versions={}
    for n in (winner,second):
        est=candidates()[n]();est.fit(a,labels[:end_train]);model=BkiModel(cols,est).calibrate(c,labels[end_train:end_cal])
        p=model.predict_proba(t)[:,1];test_results[n]=scores(y,p)
        artifact={"model":model,"columns":cols,"domain":"bki","reference":ref,"probability_ref":reference(pd.DataFrame({"probability":model.predict_proba(c)[:,1]})),"selected":n,"recent":True}
        directory=out/n;directory.mkdir();joblib.dump(artifact,directory/"model.joblib",compress=3)
        info={"schema":cols,"domain":"credit-bki","source":"ODS Alfa-Bank BKI 2022 id%10=2; recent contract features","data_sha256":sha256(source),
             "git_sha":subprocess.check_output(["git","rev-parse","HEAD"],text=True).strip(),"metrics":test_results[n],"production_eligible":False,
             "limitations":["source target not confirmed 90+/12 months","research only","known funded/labelled conditional evaluation"],"selection":n,"recent":True}
        atomic_json(directory/"metadata.json",info)
        v=f"bki-large-{n}-v1";register(registry,v,directory/"model.joblib",info);versions[n]=v
        if n==winner:pred=p.copy()
        del est,model,artifact;gc.collect()
    oldp=old.predict_proba(old_test)[:,1];test_results["frozen_previous"]=scores(y,oldp)
    rng=np.random.default_rng(42);groups=[np.where(y==i)[0] for i in [0,1]]
    from sklearn.metrics import roc_auc_score
    diffs=[]
    for _ in range(150):
        sample=np.concatenate([rng.choice(g,size=len(g),replace=True) for g in groups])
        diffs.append(roc_auc_score(y[sample],pred[sample])-roc_auc_score(y[sample],oldp[sample]))
    report={"selection":"new id%10=2, disjoint from all earlier ODS samples; tune mean temporal-ID logloss",
      "raw_features":raw_feature_count,"train_nonconstant_features":len(cols),"folds":fold_specs,
      "final_train":len(a),"calibration":len(c),"test":len(t),"test_events":int(y.sum()),"candidate_results":metrics,
      "selected":winner,"runner_up":second,"test_results":test_results,"paired_delta_auc_ci95":np.quantile(diffs,[.025,.975]).tolist(),
      "ranking_curve":outcome_curve(y,pred),"frozen_ranking_curve":outcome_curve(y,oldp),"drift":drift(t,ref),"versions":versions}
    atomic_json(out/"metrics.json",report)
    promote(registry,versions[second],research=True);promote(registry,versions[winner],research=True)
    print("Selected",winner,test_results,report["paired_delta_auc_ci95"],flush=True)
def main():
    p=argparse.ArgumentParser(description=__doc__)
    for x in ("parquet","source","output","registry","prior"):p.add_argument("--"+x,type=Path,required=True)
    a=p.parse_args();run(a.parquet,a.source,a.output,a.registry,a.prior)
if __name__=="__main__":main()
