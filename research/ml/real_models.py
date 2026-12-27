"""Model wrappers for real loan research; not a production loan-decision engine."""
from dataclasses import dataclass
import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, TransformerMixin
from sklearn.linear_model import LogisticRegression

NUM=["issued_amount","initial_loan_duration","combined_income"]
CAT=["country"]
FEATURES=NUM+CAT
TARGET="has_default_within_12_months"
DATE="loan_issued_at"

def frame(d):
    x=d[FEATURES].copy()
    for c in NUM: x[c]=pd.to_numeric(x[c],errors="raise").replace([np.inf,-np.inf],np.nan)
    for c in CAT: x[c]=x[c].fillna("__missing__").astype(str)
    return x

class WoEEncoder(BaseEstimator,TransformerMixin):
    """Fit supervised binning only on training data; unknown categories are neutral."""
    def __init__(self,bins=10,smoothing=.5):
        self.bins=bins;self.smoothing=smoothing

    def _keys(self,x,c):
        if c in NUM: return pd.cut(x[c],self.edges_[c],labels=False,include_lowest=True).fillna(-1).astype(int).astype(str)
        return x[c].astype(str)
    def fit(self,X,y):
        self.edges_={};self.maps_={}; a=np.asarray(y,dtype=int)
        for c in FEATURES:
            if c in NUM:
                values=X[c].dropna()
                cuts=np.unique(np.quantile(values,np.linspace(0,1,self.bins+1)[1:-1])) if len(values) else []
                self.edges_[c]=np.r_[-np.inf,cuts,np.inf]
            keys=self._keys(X,c)
            n=pd.DataFrame({"k":keys.to_numpy(),"y":a}).groupby("k").y.agg(["sum","count"])
            k=len(n); p=(n["sum"]+self.smoothing)/(a.sum()+k*self.smoothing)
            q=(n["count"]-n["sum"]+self.smoothing)/((1-a).sum()+k*self.smoothing)
            self.maps_[c]=np.log(p/q).to_dict()
        return self
    def transform(self,X):
        return np.column_stack([self._keys(X,c).map(self.maps_[c]).fillna(0.).to_numpy() for c in FEATURES])

def clipped_logit(p):
    p=np.clip(np.asarray(p),1e-6,1-1e-6)
    return np.log(p/(1-p)).reshape(-1,1)

@dataclass
class Calibrated:
    estimator: object
    calibration: object=None
    def raw(self,x): return self.estimator.predict_proba(frame(x))[:,1]
    def fit_calibration(self,x,y):
        self.calibration=LogisticRegression(C=1e6,max_iter=1000).fit(clipped_logit(self.raw(x)),y)
        return self
    def predict_proba(self,x):
        p=self.raw(x)
        if self.calibration is not None:p=self.calibration.predict_proba(clipped_logit(p))[:,1]
        return np.column_stack((1-p,p))

@dataclass
class Blend:
    estimators: list
    weights: object
    def predict_proba(self,x):
        p=np.column_stack([est.predict_proba(frame(x))[:,1] for est in self.estimators])@np.asarray(self.weights)
        return np.column_stack((1-p,p))
