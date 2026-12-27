import numpy as np
import pandas as pd
from ml.bki_independent_clean import rank_features,fit_calibration,apply_calibration,mixture_weights
def test_train_only_feature_rank_and_segment_calibration():
    # Contract fixtures only; not training data for the real experiment.
    y=np.tile([0,1],300)
    x=pd.DataFrame({"signal":y,"constant":np.ones(600),"other":np.tile([1,1,0,0],150)})
    assert rank_features(x,y,2)[0]=="signal"
    g=np.array(["one"]*600)
    p=.15+.5*y
    c=fit_calibration(p,y,g)
    pred=apply_calibration(p,g,c)
    assert np.isfinite(pred).all() and (pred>=0).all() and (pred<=1).all()
    w=mixture_weights(y,np.column_stack([p,1-p]))
    assert np.isclose(w.sum(),1) and w[0]>w[1]
