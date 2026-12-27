"""Contract for authorised local bank data with the exact matured 90+/12m target.
Does not read personal records, train automatically, or certify asserted provenance.
"""
import argparse,json
from pathlib import Path
import numpy as np
import pandas as pd
from .lifecycle import atomic_json,sha256

FEATURES=["amount","term_months","income_confirmed","loans_count","active_loans","total_debt",
          "monthly_payments","max_dpd_at_application","current_dpd_at_application","dpd30_12m_at_application",
          "inquiries_6m","history_months"]
REQUIRED=["application_key","issued_at","features_observed_at","outcome_observed_through","max_dpd_12m",*FEATURES]
def validate(d,meta):
    if meta.get("synthetic") is not False or meta.get("target_definition")!="90+ days past due within 12 months of issuance" or not meta.get("source") or not meta.get("provenance_verified_by"):
        raise ValueError("Authorised real-data provenance and exact target definition required")
    if d.empty or len(d.columns)!=len(REQUIRED) or set(d.columns)!=set(REQUIRED):raise ValueError("Nonempty exact anonymised contract only; no personal fields")
    keys=d.application_key.astype("string")
    if keys.isna().any() or keys.str.strip().ne(keys).any() or keys.str.len().eq(0).any() or keys.duplicated().any():raise ValueError("Unique nonblank pseudonymous key required")
    d=d.copy();d.application_key=keys
    for c in ("issued_at","features_observed_at","outcome_observed_through"):
        d[c]=pd.to_datetime(d[c],errors="raise").dt.normalize()
        if d[c].isna().any():raise ValueError("Dates required")
    cutoff=pd.Timestamp(meta.get("as_of"))
    if pd.isna(cutoff):raise ValueError("Valid as_of date required")
    cutoff=cutoff.normalize()
    if (d.outcome_observed_through<d.issued_at).any() or (d.features_observed_at>d.issued_at).any() or (d.issued_at>cutoff).any() or (d.outcome_observed_through>cutoff).any():raise ValueError("Temporal data contract violated")
    for c in FEATURES+["max_dpd_12m"]:
        d[c]=pd.to_numeric(d[c],errors="raise")
        if (d[c].dropna()<0).any() or not np.isfinite(d[c].dropna()).all():raise ValueError("Nonnegative finite feature required")
    if d[["amount","term_months"]].isna().any().any() or (d.amount<=0).any() or (d.term_months<=0).any() or (d.term_months%1!=0).any():raise ValueError("Invalid issuance amount or term")
    mature=(d.issued_at+pd.DateOffset(years=1)<=cutoff)&(d.outcome_observed_through>=d.issued_at+pd.DateOffset(years=1))
    known=mature&d.max_dpd_12m.notna()
    # Do not include an early positive from a still-immature cohort; prevents censoring bias.
    x=d.loc[known,["application_key","issued_at",*FEATURES]].copy()
    x["default90_12m"]=(d.loc[known,"max_dpd_12m"]>=90).astype(int).to_numpy()
    report={"input_rows":len(d),"mature_rows":int(mature.sum()),"mature_with_target":len(x),"events":int(x.default90_12m.sum()),
            "excluded_immature_or_unknown":int((~known).sum()),"as_of":str(cutoff.date()),"target":meta["target_definition"],
            "warning":"Operator must verify source and legal access; maturity screen is not a fairness or production approval."}
    return x,report
def split(x,val_start,val_end,cal_start,cal_end,test_start,test_end):
    times=list(map(pd.Timestamp,(val_start,val_end,cal_start,cal_end,test_start,test_end)))
    v1,v2,c1,c2,t1,t2=times
    if not v1<v2<=c1<c2<=t1<t2 or v2+pd.DateOffset(years=1)>c1 or c2+pd.DateOffset(years=1)>t1:
        raise ValueError("Invalid chronological partitions or maturity gap between selection, calibration and test")
    d=x.issued_at
    parts={"train":x[d<v1-pd.DateOffset(years=1)],
           "validation":x[(d>=v1)&(d<v2)],"calibration":x[(d>=c1)&(d<c2)],"test":x[(d>=t1)&(d<t2)]}
    if any(len(q)<100 or q.default90_12m.nunique()!=2 for q in parts.values()):raise ValueError("Insufficient independent labelled observations; no production training")
    return parts
def main():
    p=argparse.ArgumentParser(description=__doc__)
    for n in ("csv","metadata","output"):p.add_argument("--"+n,type=Path,required=True)
    a=p.parse_args()
    x,r=validate(pd.read_csv(a.csv,dtype={"application_key":"string"}),json.loads(a.metadata.read_text(encoding="utf-8")))
    r["data_sha256"]=sha256(a.csv)
    a.output.mkdir(parents=True,exist_ok=False)
    x.to_csv(a.output/"mature-anonymized.csv",index=False);atomic_json(a.output/"report.json",r);print(json.dumps(r,ensure_ascii=False,indent=2))
if __name__=="__main__":main()
