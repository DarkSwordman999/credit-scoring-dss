"""Compare a previous trusted frozen BKI model against a new one on the same real holdout."""
import argparse
from pathlib import Path
import joblib
import pandas as pd
from .real_benchmark import scores
from .lifecycle import atomic_json
from .tune import outcome_curve

def main():
    p=argparse.ArgumentParser(description=__doc__)
    for x in ("parquet","previous","candidate","output"):p.add_argument("--"+x,type=Path,required=True)
    a=p.parse_args();d=pd.read_parquet(a.parquet)
    if not (d.index%20==3).all():raise ValueError("Expected new extended disjoint remainder=3")
    t=d[d.index>=2550000];old=joblib.load(a.previous);new=joblib.load(a.candidate)["model"]
    q=old.predict_proba(t)[:,1];r=new.predict_proba(t)[:,1]
    result={"n":len(t),"selection":"id%20=3, ordered final 15%; previous source models fixed before holdout",
      "previous":scores(t.flag,q),"candidate":scores(t.flag,r),"previous_ranking_curve":outcome_curve(t.flag,q),"candidate_ranking_curve":outcome_curve(t.flag,r),
      "note":"Paired comparison on same observed test; not an approval policy or calibrated 90+/12m PD."}
    import numpy as np
    y=t.flag.to_numpy();rng=np.random.default_rng(42);groups=[np.where(y==i)[0] for i in [0,1]];diff=[]
    from sklearn.metrics import roc_auc_score
    for _ in range(150):
        sample=np.concatenate([rng.choice(g,size=len(g),replace=True) for g in groups])
        diff.append(roc_auc_score(y[sample],r[sample])-roc_auc_score(y[sample],q[sample]))
    result["paired_auc_delta_ci95"]=np.quantile(diff,[.025,.975]).tolist()
    atomic_json(a.output,result);print(result,flush=True)
if __name__=="__main__":main()
