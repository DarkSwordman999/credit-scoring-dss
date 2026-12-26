import numpy as np
import pandas as pd
from ml.train_model import demo_data
from ml.credit_model import FEATURES, TARGET, DATE, Xframe, WoE, time_splits, train

def test_time_splits_and_no_unknown_target():
    d=demo_data(5000,42)
    a,b,c,e=time_splits(d)
    assert a[DATE].max()<b[DATE].min()<c[DATE].min()<e[DATE].min()
    d.loc[0,TARGET]=np.nan
    import pytest
    with pytest.raises(ValueError): time_splits(d)
def test_woe_unknown_category():
    d=demo_data(1000,42)
    x=Xframe(d)
    model=WoE().fit(x,d[TARGET])
    x.loc[0,"education"]="new"
    assert np.isfinite(model.transform(x)).all()
def test_pd_explanation_and_reload(tmp_path):
    import joblib
    models,report,test=train(demo_data(5000,42),iterations=25)
    for name,m in models.items():
        x=test.head(10)
        joblib.dump(m,tmp_path/"m.joblib")
        m=joblib.load(tmp_path/"m.joblib")
        p=m.predict(x)
        assert np.all((p>=0)&(p<=1))
        assert np.allclose(p,1/(1+np.exp(-m.explain(x).sum(axis=1))),atol=1e-5)
        assert report["test"][name]["calibrated"]["n"]==len(test)
