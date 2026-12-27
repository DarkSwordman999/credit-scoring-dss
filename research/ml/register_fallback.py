"""Reproduce the predeclared logistic baseline on the same real training/calibration sample."""
import argparse
from pathlib import Path
import joblib
import pandas as pd
from .tune import partitions,candidates,_x
from .real_models import Calibrated
from .bki_models import BkiModel
from .bondora_data import read
from .real_benchmark import scores
from .lifecycle import load_json,atomic_json,register,promote,reference

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--kind",choices=["bki","bondora"],required=True);p.add_argument("--remainder",type=int,choices=[1,3],default=1)
    for k in ("input","candidate","registry","output"):p.add_argument("--"+k,type=Path,required=True)
    p.add_argument("--baseline-version",required=True);p.add_argument("--candidate-version",required=True)
    a=p.parse_args();d=pd.read_parquet(a.input) if a.kind=="bki" else read(a.input)
    _,tr,cal,test,_,target=partitions(d,a.kind,a.remainder)
    original=joblib.load(a.candidate);cols=original["columns"]
    m=candidates(a.kind)["logistic"]();m.fit(_x(tr,a.kind,cols),tr[target])
    wrapped=Calibrated(m).fit_calibration(cal,cal[target]) if a.kind=="bondora" else BkiModel(cols,m).calibrate(cal,cal[target])
    fallback={**original,"model":wrapped,"selected":"logistic","probability_ref":reference(pd.DataFrame({"probability":wrapped.predict_proba(_x(cal,a.kind,cols))[:,1]}))}
    a.output.mkdir(parents=True,exist_ok=False)
    joblib.dump(fallback,a.output/"model.joblib",compress=3)
    metadata=load_json(a.candidate.with_name("metadata.json"));metadata={**metadata,"selection":"logistic_baseline","metrics":scores(test[target],wrapped.predict_proba(_x(test,a.kind,cols))[:,1])}
    atomic_json(a.output/"metadata.json",metadata)
    register(a.registry,a.baseline_version,a.output/"model.joblib",metadata)
    # Explicit command installs a research-only challenger and exposes rollback.
    promote(a.registry,a.baseline_version,research=True);promote(a.registry,a.candidate_version,research=True)
    print("Research version active, logistic baseline available for rollback")
if __name__=="__main__":main()
