"""Portable wrappers for the coded BKI-data experiment (not a calibrated 90+/12m PD)."""
from dataclasses import dataclass
import numpy as np
from sklearn.linear_model import LogisticRegression
from .real_models import clipped_logit
@dataclass
class BkiModel:
    columns:list
    estimator:object
    calibrator:object=None
    def raw(self,x):
        if not set(self.columns)<=set(x.columns):raise ValueError("Missing BKI aggregate columns")
        return self.estimator.predict_proba(x[self.columns])[:,1]
    def calibrate(self,x,y):
        self.calibrator=LogisticRegression(C=1e6,max_iter=1000).fit(clipped_logit(self.raw(x)),y)
        return self
    def predict_proba(self,x):
        p=self.raw(x)
        if self.calibrator is not None:p=self.calibrator.predict_proba(clipped_logit(p))[:,1]
        return np.column_stack((1-p,p))
@dataclass
class BkiBlend:
    models:list
    weights:object
    def predict_proba(self,x):
        p=np.column_stack([m.predict_proba(x)[:,1] for m in self.models])@np.asarray(self.weights)
        return np.column_stack((1-p,p))
