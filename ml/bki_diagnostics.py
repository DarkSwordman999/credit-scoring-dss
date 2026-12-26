"""Paired confidence interval for the two predeclared strong BKI candidates."""
import argparse,json
from pathlib import Path
import numpy as np
import pandas as pd
import joblib
from sklearn.metrics import roc_auc_score
from .bki_benchmark import cohorts
def main():
    p=argparse.ArgumentParser();p.add_argument("--parquet",type=Path,required=True);p.add_argument("--models",type=Path,required=True)
    a=p.parse_args();t=cohorts(pd.read_parquet(a.parquet))[-1];y=t.flag.to_numpy()
    names=["ensemble","catboost"];pred=[joblib.load(a.models/f"{n}.joblib").predict_proba(t)[:,1] for n in names]
    pos=np.flatnonzero(y==1);neg=np.flatnonzero(y==0);rng=np.random.default_rng(42);boot=[]
    for _ in range(150):
        ix=np.r_[rng.choice(pos,len(pos),replace=True),rng.choice(neg,len(neg),replace=True)]
        boot.append([roc_auc_score(y[ix],q[ix]) for q in pred])
    b=np.asarray(boot);out={"models":{n:{"auc":float(roc_auc_score(y,p)),"bootstrap_95":np.quantile(b[:,i],[.025,.975]).tolist()} for i,(n,p) in enumerate(zip(names,pred))},
                           "paired_auc_difference_ensemble_minus_catboost":float(roc_auc_score(y,pred[0])-roc_auc_score(y,pred[1])),
                           "paired_difference_95":np.quantile(b[:,0]-b[:,1],[.025,.975]).tolist(),"bootstrap_replicates":150}
    (a.models/"diagnostics.json").write_text(json.dumps(out,indent=2),encoding="utf-8");print(json.dumps(out,indent=2))
if __name__=="__main__":main()
