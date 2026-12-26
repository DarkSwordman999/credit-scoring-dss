"""Research inference for the real-source models; neither output is a verified 90+/12m PD."""
import argparse
from pathlib import Path
import joblib
import pandas as pd
from .bki_data import aggregate,COLUMNS

def predict(model,source,kind):
    if kind=="bondora":
        return pd.DataFrame({"probability_bondora_default_12m":model.predict_proba(source)[:,1]})
    if kind=="bki":
        absent=set(COLUMNS)-set(source.columns)
        if absent:raise ValueError(f"Missing BKI source columns: {sorted(absent)}")
        x=aggregate(source[COLUMNS])
        # A category absent from a single application's history has a true count of zero.
        # New code categories are ignored until the source schema/model is reviewed.
        x=x.reindex(columns=model.columns,fill_value=0).fillna(0)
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
