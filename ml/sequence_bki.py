"""Fresh disjoint real ODS cohort: sequence features + pre-test blend selection."""
import argparse,gc,json
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.metrics import roc_auc_score,log_loss
from lightgbm import LGBMClassifier
from xgboost import XGBClassifier
from .bki_models import BkiModel,BkiBlend
from .quality import scores,outcome_curve
from .lifecycle import reference,atomic_json,sha256

def factories():
    return {
        "xgb5":lambda:XGBClassifier(n_estimators=350,max_depth=5,learning_rate=.05,subsample=.9,colsample_bytree=.8,reg_lambda=8,min_child_weight=15,tree_method="hist",max_bin=63,n_jobs=4,random_state=42,eval_metric="logloss"),
        "xgb7":lambda:XGBClassifier(n_estimators=320,max_depth=7,learning_rate=.045,subsample=.85,colsample_bytree=.65,reg_lambda=12,min_child_weight=25,tree_method="hist",max_bin=63,n_jobs=4,random_state=42,eval_metric="logloss"),
        "lgb31":lambda:LGBMClassifier(n_estimators=500,num_leaves=31,learning_rate=.035,min_child_samples=120,reg_lambda=8,max_bin=63,force_col_wise=True,n_jobs=4,verbosity=-1,random_state=42),
    }
def blend_weights(y,p):
    """Convex mixture fitted on the first ordered validation window only."""
    p=np.asarray(p,float);y=np.asarray(y,dtype=int)
    k=p.shape[1]
    result=minimize(lambda w:log_loss(y,np.clip(p@w,1e-8,1-1e-8)),np.full(k,1/k),
                    method="SLSQP",bounds=[(0.,1.)]*k,constraints=[{"type":"eq","fun":lambda w:w.sum()-1}],
                    options={"ftol":1e-10,"maxiter":200})
    if not result.success:raise ValueError("Blend optimizer failed")
    w=np.maximum(0,result.x);return w/w.sum()
def run(path,source,out,prior):
    d=pd.read_parquet(path).sort_index()
    if len(d)!=300000 or d.index.duplicated().any() or not (d.index%10==4).all() or not d.flag.isin([0,1]).all():raise ValueError("New id%10=4 cohort required")
    ids=d.index.to_numpy(copy=True);y=d.flag.to_numpy(copy=True).astype(int);idx=lambda n:int(np.searchsorted(ids,n))
    e1,e2,e3,e4=map(idx,(1500000,1800000,2250000,2550000))
    cols=[c for c in d.columns if c!="flag" and d[c].iloc[:e1].nunique()>1]
    if not any(c.startswith("seq_") for c in cols):raise ValueError("Sequence features missing")
    old=joblib.load(prior)["model"];missing=set(old.columns)-set(d.columns)
    if any("_code_" not in c and not c.startswith("latest_") for c in missing):raise ValueError("Missing prior aggregate")
    prev_test=d.iloc[e4:].reindex(columns=old.columns,fill_value=0).fillna(0)
    oldp=old.predict_proba(prev_test)[:,1];del old,prev_test
    x=d[cols].to_numpy(dtype=np.float32,copy=False);del d;gc.collect()
    view=lambda a,b:pd.DataFrame(x[a:b],columns=cols,copy=False)
    grid=factories();names=list(grid);fitness={}
    pv1=[];pv2=[]
    for name in names:
        predictions=[]
        for a,b in ((e1,e2),(e2,e3)):
            est=grid[name]();est.fit(view(0,a),y[:a]);predictions.append(est.predict_proba(view(a,b))[:,1]);del est;gc.collect()
        pv1.append(predictions[0]);pv2.append(predictions[1]);fitness[name]={"window1":scores(y[e1:e2],predictions[0]),"window2":scores(y[e2:e3],predictions[1])}
        print(name,fitness[name]["window1"]["auc"],fitness[name]["window2"]["auc"],flush=True)
    w=blend_weights(y[e1:e2],np.column_stack(pv1))
    w2=np.column_stack(pv2)@w
    fitness["blend"]={"window1":scores(y[e1:e2],np.column_stack(pv1)@w),"window2":scores(y[e2:e3],w2)}
    # Second window, disjoint from optimization of blend weights, selects model family.
    winner=min(fitness,key=lambda k:fitness[k]["window2"]["log_loss"])
    print("pre-test selected",winner,"blend weights",w,flush=True)
    out.mkdir(parents=True,exist_ok=False)
    models=[];results={};preds=[]
    cal=view(e3,e4);test=view(e4,len(ids));tr=view(0,e3)
    ref=reference(tr)
    for name in names:
        m=BkiModel(cols,grid[name]().fit(tr,y[:e3])).calibrate(cal,y[e3:e4])
        p=m.predict_proba(test)[:,1];results[name]=scores(y[e4:],p);preds.append(p);models.append(m)
        print(name,results[name],flush=True)
    blend=BkiBlend(models,w)
    results["blend"]=scores(y[e4:],blend.predict_proba(test)[:,1]);results["frozen_stage6"]=scores(y[e4:],oldp)
    selected=blend if winner=="blend" else models[names.index(winner)]
    pred=selected.predict_proba(test)[:,1];yt=y[e4:];delta=[]
    rng=np.random.default_rng(42);groups=[np.where(yt==i)[0] for i in [0,1]]
    for _ in range(150):
        sample=np.concatenate([rng.choice(g,size=len(g),replace=True) for g in groups])
        delta.append(roc_auc_score(yt[sample],pred[sample])-roc_auc_score(yt[sample],oldp[sample]))
    group_report={}
    for label,mask in {"1_contract":test.n_contracts==1,"2_to_5":test.n_contracts.between(2,5),"6plus":test.n_contracts>=6}.items():
        mask=mask.to_numpy()
        if mask.sum()>=100 and np.unique(yt[mask]).size==2:
            group_report[label]={"n":int(mask.sum()),"events":int(yt[mask].sum()),"candidate":scores(yt[mask],pred[mask]),"frozen":scores(yt[mask],oldp[mask])}
    report={"selection":"new id%10=4 disjoint; weight fit window1, model family chosen window2 logloss; no test selection",
            "source_sha256":sha256(source),"prior_sha256":sha256(prior),"features":len(cols),"train":e3,"calibration":e4-e3,"test":len(yt),"events":int(yt.sum()),
            "window1":[e1,e2],"window2":[e2,e3],"validation":fitness,"selected":winner,"blend_weights":dict(zip(names,w.tolist())),
            "test_results":results,"paired_auc_delta_ci95":np.quantile(delta,[.025,.975]).tolist(),
            "observed_contract_groups":group_report,"ranking_curve":outcome_curve(yt,pred),"frozen_ranking_curve":outcome_curve(yt,oldp)}
    atomic_json(out/"metrics.json",report)
    for name,m in list(zip(names,models))+[("blend",blend)]:
        sub=out/name;sub.mkdir()
        artifact={"model":m,"columns":cols,"domain":"bki","reference":ref,
                  "probability_ref":reference(pd.DataFrame({"probability":m.predict_proba(cal)[:,1]})),
                  "selected":name,"sequence":True,"recent":True}
        joblib.dump(artifact,sub/"model.joblib",compress=3)
        atomic_json(sub/"metadata.json",{"schema":cols,"domain":"credit-bki","source":"ODS Alfa-Bank BKI 2022 id%10=4; categorical sequence","data_sha256":sha256(source),
                       "metrics":results[name],"production_eligible":False,"limitations":["research only; target not confirmed 90+/12 months","labelled conditional evaluation"],"selection":name})
    print("FINAL",winner,results,report["paired_auc_delta_ci95"],flush=True)
def main():
    p=argparse.ArgumentParser(description=__doc__)
    for n in ("parquet","source","output","prior"):p.add_argument("--"+n,type=Path,required=True)
    a=p.parse_args();run(a.parquet,a.source,a.output,a.prior)
if __name__=="__main__":main()
