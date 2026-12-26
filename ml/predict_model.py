"""Load only model artifacts you trust. Produces PD and additive log-odds explanations, not loan decisions."""
import argparse
from pathlib import Path
import pandas as pd
import joblib

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--model",type=Path,required=True)
    ap.add_argument("--input",type=Path,required=True)
    ap.add_argument("--output",type=Path,required=True)
    a=ap.parse_args()
    model=joblib.load(a.model)
    data=pd.read_csv(a.input)
    result=model.explain(data)
    result.insert(0,"pd",model.predict(data))
    result.to_csv(a.output,index=False)
if __name__=="__main__":
    main()
