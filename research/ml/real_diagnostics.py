"""Read-only out-of-time diagnostics: constant baseline, uncertainty, calibration and cohort drift."""
import argparse,json
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score
from .bondora_data import read
from .real_benchmark import cohorts,scores
from .real_models import TARGET,NUM,CAT

def psi(reference,current):
    r=np.asarray(reference,float);c=np.asarray(current,float)
    cut=np.r_[-np.inf,np.unique(np.quantile(r,np.linspace(0,1,11)[1:-1])),np.inf]
    p=np.maximum(np.histogram(r,bins=cut)[0]/len(r),1e-6)
    q=np.maximum(np.histogram(c,bins=cut)[0]/len(c),1e-6)
    return float(np.sum((q-p)*np.log(q/p)))
def bootstrap_auc(y,p,seed=42,iterations=100):
    rng=np.random.default_rng(seed);y=np.asarray(y);p=np.asarray(p)
    pos=np.flatnonzero(y==1);neg=np.flatnonzero(y==0)
    vals=[]
    for _ in range(iterations):
        ix=np.r_[rng.choice(pos,len(pos),replace=True),rng.choice(neg,len(neg),replace=True)]
        vals.append(roc_auc_score(y[ix],p[ix]))
    return np.quantile(vals,[.025,.975]).tolist()
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--csv",type=Path,required=True);ap.add_argument("--models",type=Path,required=True)
    a=ap.parse_args();d=cohorts(read(a.csv));y=d["test"][TARGET].to_numpy()
    base=d["calibration"][TARGET].mean()
    report={"baseline_constant_calibration_rate":scores(y,np.repeat(base,len(y))),
            "numeric_psi_train_vs_test":{col:psi(d["train"][col].dropna(),d["test"][col].dropna()) for col in NUM},
            "countries":{k:q.groupby("country").agg(n=(TARGET,"size"),default_rate=(TARGET,"mean")).to_dict("index") for k,q in d.items()},
            "diagnostics":{}}
    for path in sorted(a.models.glob("*.joblib")):
        m=joblib.load(path);p=m.predict_proba(d["test"])[:,1]
        q=pd.DataFrame({"p":p,"y":y})
        # Quantile bins may collapse on discrete predictions; retain only nonempty groups.
        q["bin"]=pd.qcut(q.p,10,duplicates="drop")
        groups=q.groupby("bin",observed=True).agg(n=("y","size"),mean_pd=("p","mean"),observed=("y","mean"))
        report["diagnostics"][path.stem]={"auc_bootstrap_95":bootstrap_auc(y,p),
          "calibration_logit_slope":float(m.calibration.coef_[0,0]),
          "calibration_bins":groups.reset_index(drop=True).to_dict("records"),
          "by_country":{str(k):scores(d["test"].loc[mask,TARGET],p[mask.to_numpy()])
            for k in sorted(d["test"].country.unique()) if (mask:=d["test"].country.eq(k)).sum()>=200 and d["test"].loc[mask,TARGET].nunique()==2}}
        print(path.stem,report["diagnostics"][path.stem]["auc_bootstrap_95"],flush=True)
    (a.models/"diagnostics.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
if __name__=="__main__":main()
