"""Observed funded-portfolio ranking and financial outcome replay; no rejected-case inference."""
import argparse
from pathlib import Path
import numpy as np
import pandas as pd
from .tune import outcome_curve
from .lifecycle import atomic_json

def evaluate(d):
    required={"source_probability","actual_default"}
    if not required<=set(d.columns):raise ValueError("Missing predicted probability or observed outcome")
    p=d.source_probability.to_numpy(float);y=d.actual_default.to_numpy()
    if not np.isfinite(p).all() or not ((p>=0)&(p<=1)).all() or not np.isin(y,[0,1]).all() or len(y)==0:
        raise ValueError("Require finite probabilities and matured 0/1 outcomes")
    result={"n":len(d),"observed_default_rate":float(y.mean()),"ranking_curve":outcome_curve(y,p),
            "note":"Retrospective selection only among funded, labelled accounts; not an approval policy, counterfactual or realized savings"}
    # Monetary effects reported only if actual exposure, actual losses and actual net margin supplied.
    money=["observed_exposure","observed_loss","observed_net_margin"]
    if any(c in d for c in money):
        if not all(c in d for c in money):raise ValueError("All three observed monetary fields required")
        a=d[money].to_numpy(float)
        if not np.isfinite(a).all() or (a[:,:2]<0).any():raise ValueError("Invalid observed currency fields")
        idx=np.argsort(p,kind="stable")
        for r in result["ranking_curve"]:
            q=a[idx[:r["accepted"]]].sum(axis=0)
            r.update(zip(money,map(float,q)))
        result["money_note"]="Same-currency realized values for the observed sample only; not assumptions about rejected cases"
    return result
def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--csv",type=Path,required=True);p.add_argument("--output",type=Path,required=True)
    a=p.parse_args();atomic_json(a.output,evaluate(pd.read_csv(a.csv)))
if __name__=="__main__":main()
