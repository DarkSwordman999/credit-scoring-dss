"""Cross-environment comparison: prepare a new holdout, predict in the lean ONNX environment."""
import argparse,json
from pathlib import Path
import numpy as np
import pandas as pd
def prepare(parquet,registry,output):
    s=json.loads((registry/"active.json").read_text(encoding="utf-8"));cols=s["schema"]
    d=pd.read_parquet(parquet,filters=[("id",">=",2550000)]).sort_index()
    if len(d)!=45000 or d.index.duplicated().any() or not (d.index%10==6).all():raise ValueError("Wrong new holdout")
    missing=set(cols)-set(d)
    if any("_code_" not in k and not k.startswith("latest_") for k in missing):raise ValueError("Missing aggregate")
    x=d.reindex(columns=cols,fill_value=0).fillna(0)
    np.savez(output,features=x.to_numpy(dtype=np.float32),ids=d.index.to_numpy(),columns=np.array(cols,dtype=str))
def predict(registry,inputs,output):
    from .portable import load_active
    a,m,f=load_active(registry,"credit-bki")
    if f:raise ValueError("Frozen comparison cannot use fallback")
    z=np.load(inputs,allow_pickle=False);x=pd.DataFrame(z["features"],columns=z["columns"])
    if list(x.columns)!=a["columns"] or len(x)!=45000 or not (z["ids"]%10==6).all():raise ValueError("Unexpected frozen schema or cohort")
    p=a["model"].predict_proba(x)[:,1]
    np.save(output,np.column_stack([z["ids"],p]),allow_pickle=False)
    print(m["version"],len(x))
def main():
    p=argparse.ArgumentParser(description=__doc__);s=p.add_subparsers(dest="cmd",required=True)
    for name in ("prepare","predict"):
        q=s.add_parser(name);q.add_argument("--registry",type=Path,required=True);q.add_argument("--output",type=Path,required=True)
        q.add_argument("--parquet" if name=="prepare" else "--inputs",type=Path,required=True)
    a=p.parse_args()
    if a.cmd=="prepare":prepare(a.parquet,a.registry,a.output)
    else:predict(a.registry,a.inputs,a.output)
if __name__=="__main__":main()
