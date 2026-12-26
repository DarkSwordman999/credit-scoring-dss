"""Compare models on one documented Bondora annual-default cohort, including Adam and AdaBoost."""
import argparse,json,time,warnings
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.preprocessing import OneHotEncoder,StandardScaler
from sklearn.pipeline import Pipeline
from sklearn.linear_model import LogisticRegression
from sklearn.ensemble import AdaBoostClassifier,RandomForestClassifier,HistGradientBoostingClassifier
from sklearn.neural_network import MLPClassifier
from sklearn.metrics import roc_auc_score,roc_curve,average_precision_score,brier_score_loss,log_loss
from catboost import CatBoostClassifier
from lightgbm import LGBMClassifier
from xgboost import XGBClassifier
from .bondora_data import read
from .real_models import NUM,CAT,DATE,TARGET,FEATURES,WoEEncoder,Calibrated,Blend,frame

COHORTS={"train":("2023-01-01","2024-01-01"),"validation":("2024-01-01","2024-04-01"),
         "calibration":("2024-04-01","2024-07-01"),"test":("2025-07-01","2025-11-01")}

def cohorts(d):
    # All pre-test labels could have matured by the first test issuance.
    if pd.Timestamp(COHORTS["calibration"][1])+pd.DateOffset(years=1)>pd.Timestamp(COHORTS["test"][0]):
        raise AssertionError("Maturity gap violated")
    result={}
    for name,(lo,hi) in COHORTS.items():
        p=d[d[DATE].between(lo,hi,inclusive="left")&d[TARGET].isin([0,1])].copy().sort_values(DATE)
        if p[TARGET].nunique()!=2: raise ValueError(f"{name}: both outcomes required")
        p[TARGET]=p[TARGET].astype(int)
        result[name]=p
    return result

def preprocess():
    return ColumnTransformer([("numeric",Pipeline([("fill",SimpleImputer(strategy="median",add_indicator=True)),("scale",StandardScaler())]),NUM),
                              ("category",OneHotEncoder(handle_unknown="ignore",sparse_output=False),CAT)])
def wrap(est):return Pipeline([("preprocess",preprocess()),("estimator",est)])

def models(seed):
    return {
        "woe_logreg":Pipeline([("woe",WoEEncoder()),("estimator",LogisticRegression(max_iter=1000))]),
        "logreg":wrap(LogisticRegression(max_iter=1000)),
        "adaboost":wrap(AdaBoostClassifier(n_estimators=150,learning_rate=.5,random_state=seed)),
        "random_forest":wrap(RandomForestClassifier(n_estimators=100,max_depth=12,min_samples_leaf=40,max_features=.8,n_jobs=2,random_state=seed)),
        "hist_gradient_boost":wrap(HistGradientBoostingClassifier(max_iter=180,max_leaf_nodes=31,l2_regularization=1.,random_state=seed)),
        "catboost":CatBoostClassifier(iterations=200,depth=5,learning_rate=.07,cat_features=CAT,thread_count=2,random_seed=seed,verbose=False,allow_writing_files=False),
        "lightgbm":wrap(LGBMClassifier(n_estimators=200,learning_rate=.05,num_leaves=31,min_child_samples=80,n_jobs=2,random_state=seed,verbosity=-1)),
        "xgboost":wrap(XGBClassifier(n_estimators=200,max_depth=5,learning_rate=.06,subsample=.85,colsample_bytree=.9,n_jobs=2,random_state=seed,eval_metric="logloss")),
        "mlp_adam":wrap(MLPClassifier(hidden_layer_sizes=(64,32),activation="relu",solver="adam",alpha=.001,batch_size=512,
                                       learning_rate_init=.001,max_iter=80,early_stopping=True,validation_fraction=.15,n_iter_no_change=8,random_state=seed)),
    }

def scores(y,p):
    auc=roc_auc_score(y,p);fpr,tpr,_=roc_curve(y,p)
    return {"auc":float(auc),"gini":float(2*auc-1),"ks":float((tpr-fpr).max()),
            "pr_auc":float(average_precision_score(y,p)),"brier":float(brier_score_loss(y,p)),
            "log_loss":float(log_loss(y,p,labels=[0,1])),"mean_pd":float(np.mean(p)),"observed_default":float(np.mean(y))}
def optimal_weights(pred,y):
    pred=np.asarray(pred); n=pred.shape[1]
    if n==1:return np.ones(1)
    result=minimize(lambda w:log_loss(y,np.clip(pred@w,1e-6,1-1e-6),labels=[0,1]),np.full(n,1/n),
                    method="SLSQP",bounds=[(0.,1.)]*n,constraints=[{"type":"eq","fun":lambda w:w.sum()-1}],
                    options={"maxiter":120,"ftol":1e-10})
    return np.clip(result.x,0,1)/np.clip(result.x,0,1).sum() if result.success else np.full(n,1/n)

def run(d,out,seed=42):
    p=cohorts(d); a,v,c,t=(p[k] for k in ("train","validation","calibration","test"))
    xx,yy=frame(a),a[TARGET]
    fitted={};vp={};results={};predictions={}
    for name,m in models(seed).items():
        start=time.perf_counter();m.fit(xx,yy); elapsed=time.perf_counter()-start
        fitted[name]=m;vp[name]=m.predict_proba(frame(v))[:,1]
        results[name]={"fit_seconds":round(elapsed,3),"validation_raw":scores(v[TARGET],vp[name])}
        print(name,"fit",round(elapsed,2),"validation AUC",round(results[name]["validation_raw"]["auc"],4),flush=True)
    names=list(fitted)
    weights=optimal_weights(np.column_stack([vp[n] for n in names]),v[TARGET])
    fitted["ensemble"]=Blend([fitted[n] for n in names],weights)
    results["ensemble"]={"fit_seconds":0.0,"validation_raw":scores(v[TARGET],fitted["ensemble"].predict_proba(frame(v))[:,1])}
    # Pick primary candidate from validation, not from final test.
    selected=min(results,key=lambda n:results[n]["validation_raw"]["log_loss"])
    for name,m in fitted.items():
        cal=Calibrated(m);raw=cal.raw(t)
        start=time.perf_counter();cal.fit_calibration(c,c[TARGET]);results[name]["calibration_seconds"]=round(time.perf_counter()-start,3)
        start=time.perf_counter();pred=cal.predict_proba(t)[:,1];results[name]["predict_seconds"]=round(time.perf_counter()-start,3)
        results[name]["test_raw"]=scores(t[TARGET],raw);results[name]["test_calibrated"]=scores(t[TARGET],pred)
        predictions[name]=pred
        joblib.dump(cal,out/f"{name}.joblib",compress=3)
    # Benchmark that uses lender-assigned pricing/rating would be a different feature set;
    # explicitly exclude both from all candidate models.
    report={"source":"Bondora public loan dataset, workbook snapshot 2026-11-04",
            "source_rows":len(d),"known_outcomes":int(d[TARGET].isin([0,1]).sum()),"features":FEATURES,
            "cohorts":{k:{"n":len(q),"events":int(q[TARGET].sum()),"rate":float(q[TARGET].mean()),
                           "first":str(q[DATE].min().date()),"last":str(q[DATE].max().date()),
                           "missing_features":{col:int(q[col].isna().sum()) for col in FEATURES}} for k,q in p.items()},
            "ensemble_weights":dict(zip(names,weights.tolist())),"selected_on_validation_log_loss":selected,
            "models":results}
    return report

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--csv",type=Path,required=True);ap.add_argument("--output",type=Path,required=True)
    a=ap.parse_args();a.output.mkdir(parents=True,exist_ok=True)
    report=run(read(a.csv),a.output)
    (a.output/"benchmark.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
    print(json.dumps(report,indent=2,ensure_ascii=False))
if __name__=="__main__":main()
