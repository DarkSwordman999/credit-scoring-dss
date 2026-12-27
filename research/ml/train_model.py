"""python -m ml.train_model --demo --output artifacts/credit"""
import argparse,json
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from .baseline_scoring import make_dataset
from .credit_model import FEATURES, DATE, TARGET, train

def demo_data(n,seed):
    df=make_dataset(n).rename(columns={"default":TARGET})
    rng=np.random.default_rng(seed + 10007)
    df[DATE]=pd.Timestamp("2020-01-01")+pd.to_timedelta(rng.integers(0,1460,len(df)),unit="D")
    return df

def main():
    parser=argparse.ArgumentParser()
    source=parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--demo",action="store_true")
    source.add_argument("--csv",type=Path)
    parser.add_argument("--output",type=Path,required=True)
    parser.add_argument("--rows",type=int,default=40000)
    parser.add_argument("--iterations",type=int,default=250)
    args=parser.parse_args()
    df=demo_data(args.rows,42) if args.demo else pd.read_csv(args.csv)
    models,report,test=train(df,iterations=args.iterations)
    report["source"]="synthetic demonstration; not validated on a real portfolio" if args.demo else "user-supplied CSV; target definition must be independently verified"
    args.output.mkdir(parents=True,exist_ok=True)
    for name,model in models.items():
        joblib.dump(model,args.output/f"{name}.joblib",compress=3)
    (args.output/"metrics.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
    demo=test[FEATURES].head(3).copy()
    demo.to_csv(args.output/"example_features.csv",index=False)
    print(json.dumps(report,indent=2,ensure_ascii=False))
if __name__=="__main__":
    main()
