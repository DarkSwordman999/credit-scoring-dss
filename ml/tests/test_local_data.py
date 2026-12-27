"""Contract-only deterministic fixtures, not a training or empirical data set."""
import pandas as pd
import pytest
from ml.local_data import REQUIRED,FEATURES,validate,split
from ml.quality import scores

def test_monthly_maturity_and_target():
    meta={"synthetic":False,"target_definition":"90+ days past due within 12 months of issuance","source":"unit-contract-fixture","provenance_verified_by":"test","as_of":"2026-01-01"}
    rows=[]
    for i,issued,through,dpd in [(1,"2024-01-01","2025-01-01",90),(2,"2025-01-01","2026-01-01",89),(3,"2025-06-01","2025-12-01",180)]:
        row={k:1. for k in FEATURES};row.update(application_key=str(i),issued_at=issued,features_observed_at=issued,outcome_observed_through=through,max_dpd_12m=dpd);rows.append(row)
    x,r=validate(pd.DataFrame(rows,columns=REQUIRED),meta)
    assert r["mature_rows"]==2 and r["events"]==1 and x.default90_12m.tolist()==[1,0]
    with pytest.raises(ValueError):validate(pd.DataFrame(rows),{**meta,"synthetic":True})
    rows[0]["features_observed_at"]="2026-01-01"
    with pytest.raises(ValueError):validate(pd.DataFrame(rows),meta)
def test_pure_numpy_metrics_ties():
    from sklearn.metrics import roc_auc_score,average_precision_score,log_loss
    y=[0,1,1,0,1,0];p=[.1,.4,.4,.3,.8,.8]
    r=scores(y,p)
    assert r["auc"]==pytest.approx(roc_auc_score(y,p))
    assert r["pr_auc"]==pytest.approx(average_precision_score(y,p))
    assert r["log_loss"]==pytest.approx(log_loss(y,p))

def test_streamed_real_sample():
    import os
    p=os.environ.get("BKI_LARGE_PARQUET")
    if not p:pytest.skip("Set actual new streamed ODS parquet")
    import pyarrow.parquet as pq
    d=pd.read_parquet(p,columns=["flag"])
    assert len(d)==300000 and d.index.is_unique and (d.index%10==2).all() and d.flag.isin([0,1]).all()
    assert len(pq.ParquetFile(p).schema.names)==1153+2


def test_local_input_fail_closed():
    meta={"synthetic":False,"target_definition":"90+ days past due within 12 months of issuance","source":"unit-contract-fixture","provenance_verified_by":"test","as_of":"2026-01-01"}
    row={k:1. for k in FEATURES}
    row.update(application_key="001",issued_at="2024-01-01",features_observed_at="2024-01-01",outcome_observed_through="2025-01-01",max_dpd_12m=90)
    for change in ({"application_key":" "},{"amount":None},{"term_months":1.5},{"outcome_observed_through":"2023-12-31"}):
        with pytest.raises(ValueError):validate(pd.DataFrame([{**row,**change}]),meta)
    with pytest.raises(ValueError):validate(pd.DataFrame([row]),{**meta,"as_of":None})
    with pytest.raises(ValueError):validate(pd.DataFrame(columns=REQUIRED),meta)
    x,_=validate(pd.DataFrame([row]),meta)
    assert x.application_key.iloc[0]=="001"


def test_every_selection_stage_has_maturity_gap():
    # Deterministic contract-only test; no performance measurement or model fitting.
    rows=[]
    for date in ("2020-01-01","2021-02-01","2023-02-01","2025-02-01"):
        rows.extend({"issued_at":pd.Timestamp(date),"default90_12m":i%2} for i in range(100))
    x=pd.DataFrame(rows)
    windows=("2021-01-01","2022-01-01","2023-01-01","2024-01-01","2025-01-01","2026-01-01")
    # Training labels must mature before the first validation decision.
    x.loc[x.issued_at.eq(pd.Timestamp("2020-01-01")),"issued_at"]=pd.Timestamp("2019-12-31")
    assert all(len(p)==100 for p in split(x,*windows).values())
    with pytest.raises(ValueError,match="maturity gap"):
        split(x,*windows[:2],"2022-02-01",*windows[3:])
    with pytest.raises(ValueError,match="maturity gap"):
        split(x,*windows[:4],"2024-02-01",windows[5])
