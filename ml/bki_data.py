"""Aggregate actual Alfa-Bank/ODS anonymised credit histories by application."""
import argparse,zipfile
from pathlib import Path
import numpy as np
import pandas as pd

FLAGS=["is_zero_loans5","is_zero_loans530","is_zero_loans3060","is_zero_loans6090","is_zero_loans90",
       "is_zero_util","is_zero_over2limit","is_zero_maxover2limit","pclose_flag","fclose_flag"]
CODES=["pre_since_opened","pre_loans90","pre_util","enc_loans_credit_status","enc_loans_credit_type","enc_loans_account_holder_type"]
PAY=[f"enc_paym_{i}" for i in range(25)]
COLUMNS=["id","rn"]+FLAGS+CODES+PAY

def extract_archive(zpath,out):
    out.mkdir(parents=True,exist_ok=True)
    with zipfile.ZipFile(zpath) as z:
        # Restrict extraction to known filenames, not arbitrary archive paths.
        expected=["data_for_competition/train_target.csv","data_for_competition/description.xlsx"]+[f"data_for_competition/train_data/train_data_{i}.pq" for i in range(12)]
        for name in expected:
            path=out/Path(name).name
            if not path.exists():
                with z.open(name) as src, open(path,"wb") as dst:
                    import shutil
                    shutil.copyfileobj(src,dst)
def aggregate(frame):
    if frame.id.isna().any():raise ValueError("Missing application ID")
    groups=frame.groupby("id",sort=True)
    n=groups.size()
    features=pd.DataFrame({"n_contracts":n})
    # Flags: count and proportion. Codes are deliberately not interpreted as amounts or durations.
    for c in FLAGS:
        if not frame[c].dropna().isin([0,1]).all():raise ValueError(f"{c}: unexpected flag values")
        features[c+"_yes"]=groups[c].sum()
        features[c+"_share"]=groups[c].mean()
    for c in CODES:
        hist=pd.crosstab(frame.id,frame[c]).astype("float32")
        hist.columns=[f"{c}_code_{int(k)}" for k in hist.columns]
        features=features.join(hist,how="left")
    # Distributions of observed payment codes, retaining recent vs longer windows.
    for period,cols in (("recent6",PAY[:6]),("history25",PAY)):
        raw=frame[cols].to_numpy()
        for code in sorted(np.unique(raw[~pd.isna(raw)])):
            match=np.sum(raw==code,axis=1)
            totals=pd.Series(match,index=frame.id).groupby(level=0).sum()
            features[f"pay_{period}_code_{int(code)}"]=totals/(len(cols)*n)
    return features.astype("float32")


# All additional fields are encoded categories with random code assignment.
# Source description confirms rn orders contracts by opening date; use latest contract codes only.
EXTRA=["pre_since_confirmed","pre_pterm","pre_fterm","pre_till_pclose","pre_till_fclose",
       "pre_loans_credit_limit","pre_loans_next_pay_summ","pre_loans_outstanding",
       "pre_loans_total_overdue","pre_loans_max_overdue_sum","pre_loans_credit_cost_rate",
       "pre_loans5","pre_loans530","pre_loans3060","pre_loans6090",
       "pre_over2limit","pre_maxover2limit","enc_loans_account_cur"]
def aggregate_extended(frame,recent=False):
    if frame.duplicated(["id","rn"]).any():raise ValueError("Duplicate contract ordering")
    base=aggregate(frame)
    count=base["n_contracts"]
    latest=frame.sort_values(["id","rn"]).groupby("id",sort=True).tail(1).set_index("id")
    parts=[base]
    for c in EXTRA:
        hist=pd.crosstab(frame.id,frame[c]).astype("float32")
        hist.columns=[f"{c}_code_{int(k)}" for k in hist.columns]
        parts.append(hist)
        parts.append(hist.div(count,axis=0).add_suffix("_share"))
    for c in CODES+EXTRA+PAY[:3]+FLAGS:
        # One-hot of latest known contract, not ordinal interpretation of code values.
        hist=pd.get_dummies(latest[c].astype("Int64"),prefix=f"latest_{c}",dtype="float32")
        parts.append(hist)
    if recent:
        # Additional categorical counts among up to three most recently opened contracts.
        # rn is ordering only, codes are not ordinal amounts or durations.
        r=frame.sort_values(["id","rn"],ascending=[True,False]).groupby("id",sort=False).head(3)
        for c in CODES+EXTRA+FLAGS+PAY[:3]:
            h=pd.crosstab(r.id,r[c]).astype("float32")
            h.columns=[f"recent3_{c}_code_{int(k)}" for k in h.columns]
            parts.append(h)
    return pd.concat(parts,axis=1).astype("float32")

def build(directory,step=10,remainder=0,extended=False,recent=False):
    import pyarrow.parquet as pq
    if recent and not extended:raise ValueError("recent requires extended schema")
    if step<1 or not 0<=remainder<step:raise ValueError("invalid sampling step/remainder")
    target=pd.read_csv(directory/"train_target.csv")
    if target.id.duplicated().any() or not target.flag.isin([0,1]).all():raise ValueError("Invalid labelled source")
    selected=target[target.id%step==remainder].set_index("id")
    frames=[];products=0
    for path in sorted(directory.glob("train_data_*.pq")):
        f=pq.ParquetFile(path)
        # Read each real partition and keep a fixed, outcome-independent ID sample.
        d=f.read(columns=COLUMNS+EXTRA if extended else COLUMNS).to_pandas()
        d=d[d.id%step==remainder];products+=len(d)
        frames.append(aggregate_extended(d,recent=recent) if extended else aggregate(d));print(path.name,len(d),len(frames[-1]),flush=True)
    if not frames:raise ValueError("No BKI partitions")
    x=pd.concat(frames,axis=0).sort_index()
    if x.index.duplicated().any():raise ValueError("An application crossed archive partitions; merge histories before aggregation")
    if set(x.index)!=set(selected.index):raise ValueError("Incomplete history or unmatched label")
    x=x.fillna(0).join(selected[["flag"]])
    return x,{"all_labelled_applications":len(target),"sampled_applications":len(x),"sampled_credit_products":products,
              "features":len(x.columns)-1,"selection":f"id % {step} == {remainder}","step":step,"remainder":remainder,"extended":extended,"recent":recent}

def build_streamed(directory,output,spool,step,remainder,extended=True,recent=False):
    """Disk-backed feature generation; never concatenates all wide partitions in RAM."""
    import pyarrow as pa
    import pyarrow.parquet as pq
    from pathlib import Path
    if step<1 or not 0<=remainder<step or (recent and not extended):
        raise ValueError("Invalid sample/configuration")
    target=pd.read_csv(directory/"train_target.csv")
    if target.id.duplicated().any() or not target.flag.isin([0,1]).all():raise ValueError("Invalid target")
    selected=target[target.id%step==remainder].set_index("id")
    spool.mkdir(parents=True,exist_ok=False);columns=set();paths=[];seen=set();products=0
    for p in sorted(directory.glob("train_data_*.pq")):
        d=pq.read_table(p,columns=COLUMNS+EXTRA if extended else COLUMNS).to_pandas()
        d=d[d.id%step==remainder];products+=len(d)
        x=aggregate_extended(d,recent=recent) if extended else aggregate(d)
        ids=set(x.index)
        if seen&ids:raise ValueError("An application crossed archive partitions")
        seen.update(ids);columns.update(x.columns)
        f=spool/(p.stem+".parquet");x.to_parquet(f);paths.append(f)
        print(p.name,len(d),len(x),len(x.columns),flush=True)
        del d,x
    if seen!=set(selected.index):raise ValueError("Incomplete history or unmatched label")
    cols=sorted(columns);writer=None
    try:
        for path in paths:
            x=pd.read_parquet(path).reindex(columns=cols).fillna(0).astype("float32")
            x=x.join(selected[["flag"]])
            arrow=pa.Table.from_pandas(x,preserve_index=True)
            if writer is None:writer=pq.ParquetWriter(output,arrow.schema,compression="zstd")
            writer.write_table(arrow);del x,arrow
    finally:
        if writer is not None:writer.close()
    return {"all_labelled_applications":len(target),"sampled_applications":len(seen),"sampled_credit_products":products,
            "features":len(cols),"selection":f"id % {step} == {remainder}","step":step,"remainder":remainder,"extended":extended,"recent":recent,"streamed":True}
def main():
    ap=argparse.ArgumentParser()
    ap.add_argument("--archive",type=Path,required=True);ap.add_argument("--work-dir",type=Path,required=True)
    ap.add_argument("--output",type=Path,required=True);ap.add_argument("--step",type=int,default=10)
    ap.add_argument("--remainder",type=int,default=0);ap.add_argument("--extended",action="store_true");ap.add_argument("--recent",action="store_true");ap.add_argument("--spool",type=Path)
    a=ap.parse_args();extract_archive(a.archive,a.work_dir)
    if a.spool:meta=build_streamed(a.work_dir,a.output,a.spool,a.step,a.remainder,a.extended,a.recent)
    else:
        x,meta=build(a.work_dir,a.step,a.remainder,a.extended,a.recent);x.to_parquet(a.output)
    import json
    a.output.with_suffix(".json").write_text(json.dumps(meta,indent=2),encoding="utf-8");print(meta,flush=True)
if __name__=="__main__":main()
