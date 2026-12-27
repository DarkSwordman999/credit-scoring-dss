import os
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
import pytest
from ml.bki_benchmark import cohorts
from ml.predict_real import predict
from ml.bki_data import COLUMNS,EXTRA,schema_kind

def test_id_order_and_disjoint():
    p=os.environ.get("BKI_FEATURES_PARQUET")
    if not p:pytest.skip("Set BKI_FEATURES_PARQUET")
    d=pd.read_parquet(p);a,b,c,t=cohorts(d)
    assert a.index.max()<b.index.min()<c.index.min()<t.index.min()
    assert sum(map(len,(a,b,c,t)))==len(d)
    assert "id" not in d.columns and "flag" in d.columns
def test_actual_raw_inference():
    raw=os.environ.get("BKI_REAL_SHARD");model=os.environ.get("BKI_MODEL")
    if not raw or not model:pytest.skip("Set BKI_REAL_SHARD and BKI_MODEL")
    import pyarrow.parquet as pq
    artifact=joblib.load(model)
    cols=artifact["columns"] if isinstance(artifact,dict) else artifact.columns
    extended,_,_=schema_kind(cols)
    f=pq.ParquetFile(raw)
    d=next(f.iter_batches(batch_size=2000,columns=COLUMNS+(EXTRA if extended else []))).to_pandas()
    # Discard last possibly incomplete application's history.
    d=d[d.id!=d.id.iloc[-1]]
    out=predict(artifact,d,"bki")
    assert len(out)==d.id.nunique()
    p=out.probability_ods_flag
    assert np.isfinite(p).all() and p.between(0,1).all()
