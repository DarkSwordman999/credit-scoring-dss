import os
from pathlib import Path
import numpy as np
import pandas as pd
import pytest
from ml.bondora_data import read
from ml.real_benchmark import cohorts,optimal_weights,scores
from ml.real_models import TARGET,DATE,frame,FEATURES,WoEEncoder

@pytest.fixture(scope="module")
def observed():
    path=os.environ.get("BONDORA_ORIGIN_CSV")
    if not path:pytest.skip("Set BONDORA_ORIGIN_CSV to verify the real-source experiment")
    return read(Path(path))
def test_real_cohorts(observed):
    p=cohorts(observed)
    assert p["calibration"][DATE].max()+pd.DateOffset(years=1)<p["test"][DATE].min()
    assert all(x[TARGET].isin([0,1]).all() for x in p.values())
    assert len(set.intersection(*(set(x.index) for x in p.values())))==0
    assert list(frame(p["train"]).columns)==FEATURES
def test_woe_real_data(observed):
    d=cohorts(observed)["train"].head(3000)
    x=frame(d); w=WoEEncoder().fit(x,d[TARGET]);z=w.transform(x)
    assert z.shape==(len(x),len(FEATURES)) and np.isfinite(z).all()
def test_constant_baseline_real_data(observed):
    p=cohorts(observed);y=p["test"][TARGET].to_numpy();base=p["calibration"][TARGET].mean()
    assert scores(y,np.repeat(base,len(y)))["auc"]==.5
