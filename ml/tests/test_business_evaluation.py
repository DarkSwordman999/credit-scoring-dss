"""Contract checks plus real ODS outcome evaluation when data are available."""
import os
import joblib
import pandas as pd
import pytest
from ml.business_evaluation import evaluate

def test_observed_only_contract():
    with pytest.raises(ValueError):evaluate(pd.DataFrame({"source_probability":[.1],"actual_default":[None]}))
    with pytest.raises(ValueError):evaluate(pd.DataFrame({"source_probability":[.1],"actual_default":[1],"observed_exposure":[100]}))

def test_real_ods_ranking():
    path=os.environ.get("CREDIT_BKI_DATA");model=os.environ.get("CREDIT_BKI_MODEL")
    if not path or not model:pytest.skip("Set actual real source and model")
    raw=pd.read_parquet(path);t=raw[raw.index>=2550000];a=joblib.load(model)
    p=a["model"].predict_proba(t[a["columns"]])[:,1]
    result=evaluate(pd.DataFrame({"source_probability":p,"actual_default":t.flag.to_numpy()}))
    assert result["ranking_curve"][-1]["observed_default_events"]==int(t.flag.sum())
    assert result["ranking_curve"][-1]["accepted"]==len(t)
    assert "observed_loss" not in result["ranking_curve"][0]
