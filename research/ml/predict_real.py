"""Research inference for the real-source models; neither output is a verified 90+/12m PD."""
import argparse
from pathlib import Path
import joblib
import pandas as pd
from .bki_data import aggregate_for_schema

def predict(model,source,kind):
    artifact=model if isinstance(model,dict) else None
    if artifact is not None:model=artifact["model"]
    if kind=="bondora":
        return pd.DataFrame({"probability_bondora_default_12m":model.predict_proba(source)[:,1]})
    if kind=="bki":
        cols=artifact["columns"] if artifact is not None else model.columns
        x,_=aggregate_for_schema(source,cols)
        return pd.DataFrame({"id":x.index,"probability_ods_flag":model.predict_proba(x)[:,1]})
    raise ValueError(f"Unsupported source {kind}")

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--kind",choices=["bondora","bki"],required=True)
    for k in ("model","input","output"):p.add_argument("--"+k,type=Path,required=True)
    a=p.parse_args()
    d=pd.read_parquet(a.input) if a.input.suffix in (".pq",".parquet") else pd.read_csv(a.input)
    result=predict(joblib.load(a.model),d,a.kind)
    result.to_csv(a.output,index=False)
if __name__=="__main__":main()
