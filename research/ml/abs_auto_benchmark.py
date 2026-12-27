"""Research-only observed monthly 90+ DPD in auto-ABS loans, not consumer-bank PD."""
import argparse,hashlib
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
from sklearn.base import clone
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.neural_network import MLPClassifier
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler,OneHotEncoder
from .quality import scores
from .lifecycle import atomic_json,sha256

DATES=["originationDate","originalFirstPaymentDate","reportingPeriodEndingDate"]
NUM=["originalLoanAmount","originalLoanTerm","obligorCreditScore","paymentToIncomePercentage"]
CAT=["obligorIncomeVerificationLevelCode","obligorEmploymentVerificationCode","coObligorIndicator"]
FEATURES=NUM+CAT
COLS=["assetNumber",*DATES,"currentDelinquencyStatus",*FEATURES]
def normalize(d):
    d=d.copy()
    d.assetNumber=d.assetNumber.astype(str).str.strip()
    for c in DATES:d[c]=pd.to_datetime(d[c],format="mixed",errors="coerce")
    for c in NUM+["currentDelinquencyStatus"]:d[c]=pd.to_numeric(d[c],errors="coerce")
    for c in CAT:
        d[c]=d[c].astype("string").fillna("missing").str.strip().str.lower().astype(str)
    d.loc[~d.obligorCreditScore.between(1,1000),"obligorCreditScore"]=np.nan
    d.loc[~d.paymentToIncomePercentage.between(0,1.5),"paymentToIncomePercentage"]=np.nan
    d.loc[~(d.originalLoanAmount>0),"originalLoanAmount"]=np.nan
    d.loc[~d.originalLoanTerm.between(1,120),"originalLoanTerm"]=np.nan
    d.loc[~d.currentDelinquencyStatus.between(0,1000),"currentDelinquencyStatus"]=np.nan
    return d[d.assetNumber.str.fullmatch(r"[0-9]+")&d[DATES].notna().all(axis=1)]
def cohort(d):
    """Require coverage from first scheduled payment month through month 12; conflicting revisions excluded."""
    d=normalize(d)
    issue=d.originationDate;report=d.reportingPeriodEndingDate;first=d.originalFirstPaymentDate
    d=d.assign(age=(report.dt.year-issue.dt.year)*12+report.dt.month-issue.dt.month,
               pay_age=(first.dt.year-issue.dt.year)*12+first.dt.month-issue.dt.month)
    grouped=d.groupby("assetNumber",sort=False)
    good=grouped.agg(first_age=("age","min"),issue=("originationDate","min"),pay_age=("pay_age","min"),
                      date_count=("originationDate","nunique"),pay_count=("originalFirstPaymentDate","nunique"))
    good=good[(good.first_age<=good.pay_age)&good.pay_age.between(0,2)&good.date_count.eq(1)&good.pay_count.eq(1)]
    e=d[d.assetNumber.isin(good.index)&(d.age>=d.pay_age)&(d.age<=12)].drop_duplicates(["assetNumber","age","currentDelinquencyStatus"])
    periods=e.groupby(["assetNumber","age"]).currentDelinquencyStatus.agg(["size","min","max"]).reset_index()
    periods=periods[periods["size"].eq(1)&periods["min"].notna()]
    coverage=periods.groupby("assetNumber").agg(n=("age","nunique"),last=("age","max"),max_dpd=("max","max"))
    labels=good.join(coverage)
    labels=labels[(labels.n==13-labels.pay_age)&labels["last"].eq(12)].copy()
    # Only the earliest available report's original attributes; conflicting initial duplicates fail closed.
    earliest=d[d.age==grouped.age.transform("min")][["assetNumber",*FEATURES]].drop_duplicates()
    earliest=earliest[~earliest.assetNumber.duplicated(keep=False)].set_index("assetNumber")
    z=labels.join(earliest,how="inner")
    z["label"]=(z.max_dpd>=90).astype(int)
    return z[["issue","label",*FEATURES]],{"raw_valid_rows":len(d),"unique_assets":d.assetNumber.nunique(),
      "first_payment_observed":len(good),"full_monthly_coverage":len(labels),"usable":len(z),"events":int(z.label.sum()),
      "first_issue":str(z.issue.min().date()),"last_issue":str(z.issue.max().date())}

def read_dir(path):
    files=sorted(p for p in path.glob("*.parquet") if p.name!="first.parquet")
    if not files:raise ValueError(f"No files: {path}")
    frames=[normalize(pd.read_parquet(p,columns=COLS)) for p in files]
    # Normalize per-file before combining mixed schema vintages.
    d=pd.concat(frames,ignore_index=True);z,report=cohort(d)
    report["files"]=len(files)
    report["file_manifest_sha256"]=hashlib.sha256("\n".join(f"{p.name}:{sha256(p)}" for p in files).encode()).hexdigest()
    return z,report

def preprocess(scale=True):
    num=make_pipeline(SimpleImputer(strategy="median",add_indicator=True),StandardScaler()) if scale else SimpleImputer(strategy="median",add_indicator=True)
    return ColumnTransformer([("numeric",num,NUM),("categorical",OneHotEncoder(handle_unknown="ignore",sparse_output=False),CAT)])
def candidates():
    return {
     "bureau_score_only":make_pipeline(ColumnTransformer([("score",make_pipeline(SimpleImputer(strategy="median",add_indicator=True),StandardScaler()),["obligorCreditScore"])]),LogisticRegression(C=.5,max_iter=500)),
     "logistic":make_pipeline(preprocess(),LogisticRegression(C=.5,max_iter=500)),
     "hist_gradient":make_pipeline(preprocess(False),HistGradientBoostingClassifier(max_iter=150,max_leaf_nodes=15,min_samples_leaf=55,learning_rate=.05,l2_regularization=3.,early_stopping=False,random_state=42)),
     "mlp_adam":make_pipeline(preprocess(),MLPClassifier(hidden_layer_sizes=(32,16),solver="adam",alpha=.02,batch_size=256,max_iter=100,early_stopping=False,random_state=42))}
def logits(p):
    p=np.clip(np.asarray(p),1e-6,1-1e-6)
    return np.log(p/(1-p)).reshape(-1,1)
def run(dirs,output):
    data={};reports={}
    for name,p in dirs.items():
        data[name],reports[name]=read_dir(p);print(name,reports[name],flush=True)
    occurrences=pd.Series([str(i) for z in data.values() for i in z.index])
    repeated=set(occurrences[occurrences.duplicated(keep=False)])
    for name,z in data.items():data[name]=z[~z.index.isin(repeated)]
    dev=data["2023_1"];cal=data["2024_1"];test=data["2025_3"]
    # Model selection on disjoint dev rows, separately calibrated on later old vintage;
    # all development labels mature before the untouched new test is originated.
    if max(dev.issue.max(),cal.issue.max())+pd.DateOffset(years=1)>=test.issue.min():
        raise ValueError("Maturity gap before test not satisfied")
    val_mask=pd.util.hash_pandas_object(dev.index.to_series(),index=False)%5==0
    tr=dev[~val_mask.to_numpy()];v=dev[val_mask.to_numpy()]
    for z in (tr,v,cal,test):
        if len(z)<100 or z.label.nunique()!=2:raise ValueError("Insufficient independent outcomes")
    grid=candidates();record={};val_predictions={}
    for n,m in grid.items():
        m.fit(tr[FEATURES],tr.label)
        p=m.predict_proba(v[FEATURES])[:,1];val_predictions[n]=p
        record[n]={"validation":scores(v.label,p)}
        print(n,record[n],flush=True)
    top=sorted(record,key=lambda n:record[n]["validation"]["log_loss"])[:2]
    record["blend"]={"validation":scores(v.label,(val_predictions[top[0]]+val_predictions[top[1]])/2)}
    chosen=min(record,key=lambda n:record[n]["validation"]["log_loss"])
    print("Selected pre-test",chosen,top,flush=True)
    models={n:clone(m).fit(dev[FEATURES],dev.label) for n,m in grid.items()}
    def raw(n,z):
        if n=="blend":return np.mean([models[k].predict_proba(z[FEATURES])[:,1] for k in top],axis=0)
        return models[n].predict_proba(z[FEATURES])[:,1]
    calibrators={}
    for n in record:
        c=LogisticRegression(max_iter=500,C=1e6).fit(logits(raw(n,cal)),cal.label);calibrators[n]=c
        p=c.predict_proba(logits(raw(n,test)))[:,1]
        record[n]["untouched_2025_test"]=scores(test.label,p)
    report={"description":"real SEC monthly auto-ABS snapshots from public filing mirror; complete-case observed 90+ DPD within first 12 months; not maximum daily DPD",
            "source_selection":reports,"duplicate_asset_ids_excluded":len(repeated),
            "fit":{"n":len(tr),"events":int(tr.label.sum())},"validation":{"n":len(v),"events":int(v.label.sum())},
            "final_train":{"n":len(dev),"events":int(dev.label.sum())},"calibration":{"n":len(cal),"events":int(cal.label.sum())},
            "untouched_test":{"n":len(test),"events":int(test.label.sum()),"from":str(test.issue.min().date()),"to":str(test.issue.max().date())},
            "intermediate_2024_4_not_used":"outcomes not mature by test origination; excluded from fitting/calibration",
            "selected":chosen,"blend_components":top,"models":record,"limitations":["securitized auto loans, not unsecured bank applications","monthly snapshots only","complete-case selection excludes loans with missing early/terminal reports; prevalence not portfolio PD","research only"]}
    output.mkdir(parents=True,exist_ok=False);atomic_json(output/"metrics.json",report)
    joblib.dump({"selected":chosen,"models":models,"calibrators":calibrators,"blend_components":top,"schema":FEATURES,"research_only":True},output/"model.joblib",compress=3)
    print("FINAL",chosen,report["untouched_test"],{k:m["untouched_2025_test"] for k,m in record.items()},flush=True)
def main():
    p=argparse.ArgumentParser(description=__doc__)
    for n in ("2023_1","2024_1","2024_4","2025_3","output"):p.add_argument("--"+n,type=Path,required=True)
    a=p.parse_args();q=vars(a);run({n:q[n] for n in ("2023_1","2024_1","2024_4","2025_3")},a.output)
if __name__=="__main__":main()
