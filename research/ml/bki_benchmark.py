"""Ordered-ID comparison on Alfa/ODS credit histories. ID is solely a split key."""
import argparse,json,time
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.linear_model import LogisticRegression
from sklearn.ensemble import AdaBoostClassifier,RandomForestClassifier,HistGradientBoostingClassifier
from sklearn.neural_network import MLPClassifier
from lightgbm import LGBMClassifier
from catboost import CatBoostClassifier
from xgboost import XGBClassifier
from .bki_models import BkiModel,BkiBlend
from .real_benchmark import scores,optimal_weights

def cohorts(d):
    # Source description.xlsx confirms ID ordering; calendar dates and maturity horizon are undisclosed.
    boundaries=(0,1800000,2250000,2550000,3000000)
    if d.index.duplicated().any():raise ValueError("Duplicate application")
    groups=[d[(d.index>=a)&(d.index<b)].sort_index() for a,b in zip(boundaries,boundaries[1:])]
    if any(x.flag.nunique()!=2 for x in groups):raise ValueError("Incomplete cohorts")
    return groups
def models(seed):
    return {"logistic":make_pipeline(StandardScaler(),LogisticRegression(max_iter=1000)),
        "adaboost":AdaBoostClassifier(n_estimators=80,learning_rate=.4,random_state=seed),
        "random_forest":RandomForestClassifier(n_estimators=60,max_depth=14,min_samples_leaf=40,max_features="sqrt",n_jobs=2,random_state=seed),
        "hist_gradient":HistGradientBoostingClassifier(max_iter=150,max_leaf_nodes=31,l2_regularization=1.,random_state=seed),
        "catboost":CatBoostClassifier(iterations=200,depth=6,learning_rate=.08,thread_count=2,random_seed=seed,verbose=False,allow_writing_files=False),
        "lightgbm":LGBMClassifier(n_estimators=200,learning_rate=.05,num_leaves=31,min_child_samples=80,n_jobs=2,random_state=seed,verbosity=-1),
        "xgboost":XGBClassifier(n_estimators=200,max_depth=5,learning_rate=.06,subsample=.85,colsample_bytree=.8,n_jobs=2,random_state=seed,eval_metric="logloss"),
        "mlp_adam":make_pipeline(StandardScaler(),MLPClassifier(hidden_layer_sizes=(64,32),solver="adam",alpha=.001,batch_size=1024,learning_rate_init=.001,max_iter=60,early_stopping=True,validation_fraction=.15,n_iter_no_change=6,random_state=seed))}
def run(d,out,seed=42):
    a,v,c,t=cohorts(d);names=[col for col in a.columns if col!="flag"];results={};vp={};fitted={}
    for name,m in models(seed).items():
        start=time.perf_counter();m.fit(a[names],a.flag);elapsed=time.perf_counter()-start
        fitted[name]=m;vp[name]=m.predict_proba(v[names])[:,1]
        results[name]={"fit_seconds":round(elapsed,3),"validation_raw":scores(v.flag,vp[name])}
        print(name,"fit",round(elapsed,2),"validation AUC",round(results[name]["validation_raw"]["auc"],4),flush=True)
    order=list(fitted);weights=optimal_weights(np.column_stack([vp[n] for n in order]),v.flag)
    fitted["ensemble"]=BkiBlend([fitted[n] for n in order],weights)
    results["ensemble"]={"fit_seconds":0.0,"validation_raw":scores(v.flag,fitted["ensemble"].predict_proba(v[names])[:,1])}
    selected=min(results,key=lambda n:results[n]["validation_raw"]["log_loss"])
    for name,m in fitted.items():
        w=BkiModel(names,m);p=w.raw(t);w.calibrate(c,c.flag);q=w.predict_proba(t)[:,1]
        results[name]["test_raw"]=scores(t.flag,p);results[name]["test_calibrated"]=scores(t.flag,q)
        joblib.dump(w,out/f"{name}.joblib",compress=3)
    return {"source":"ODS Alfa-Bank BKI 2022 competition; flag is source-defined default, exact horizon unspecified",
        "sample_n":len(d),"features":len(names),"cohorts":{k:{"n":len(q),"events":int(q.flag.sum()),"rate":float(q.flag.mean()),
            "first_id":int(q.index.min()),"last_id":int(q.index.max())} for k,q in zip(("train","validation","calibration","test"),(a,v,c,t))},
        "baseline_constant":scores(t.flag,np.repeat(c.flag.mean(),len(t))),
        "ensemble_weights":dict(zip(order,weights.tolist())),"selected_on_validation_log_loss":selected,"models":results}
def main():
    p=argparse.ArgumentParser();p.add_argument("--parquet",type=Path,required=True);p.add_argument("--output",type=Path,required=True)
    a=p.parse_args();a.output.mkdir(exist_ok=True,parents=True);report=run(pd.read_parquet(a.parquet),a.output)
    (a.output/"benchmark.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8");print(json.dumps(report,indent=2,ensure_ascii=False))
if __name__=="__main__":main()
