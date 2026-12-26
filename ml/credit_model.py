"""Research PD models; the outcome must be known, not inferred from missing values."""
from dataclasses import dataclass
import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score, roc_curve, brier_score_loss, log_loss
from catboost import CatBoostClassifier, Pool

NUM = ["age", "income", "amount", "term", "pdn", "max_delay", "inquiries_6m", "employment_years"]
CAT = ["education", "channel"]
FEATURES = NUM + CAT
TARGET = "default_90d_12m"
DATE = "issued_at"

def Xframe(df):
    absent = set(FEATURES) - set(df.columns)
    if absent:
        raise ValueError(f"Missing features: {sorted(absent)}")
    x = df[FEATURES].copy()
    for col in NUM:
        x[col] = pd.to_numeric(x[col], errors="raise").replace([np.inf, -np.inf], np.nan)
    for col in CAT:
        x[col] = x[col].fillna("__missing__").astype(str)
    return x

class WoE:
    """Quantile bins and regularised log odds of default estimated on training only."""
    def __init__(self, bins=8, smoothing=0.5):
        self.bins, self.smoothing = bins, smoothing
        self.edges, self.maps = {}, {}

    def _keys(self, x, col):
        if col in NUM:
            return pd.cut(x[col], self.edges[col], labels=False, include_lowest=True).fillna(-1).astype(int).astype(str)
        return x[col].astype(str)

    def fit(self, x, y):
        y = np.asarray(y, dtype=int)
        for col in FEATURES:
            if col in NUM:
                values = x[col].dropna()
                cuts = np.unique(np.quantile(values, np.linspace(0, 1, self.bins + 1)[1:-1])) if len(values) else []
                self.edges[col] = np.r_[-np.inf, cuts, np.inf]
            keys = self._keys(x, col)
            counts = pd.DataFrame({"key": keys.to_numpy(), "y": y}).groupby("key").y.agg(["sum", "count"])
            k = len(counts)
            event = (counts["sum"] + self.smoothing) / (y.sum() + k * self.smoothing)
            nonevent = (counts["count"] - counts["sum"] + self.smoothing) / ((1-y).sum() + k*self.smoothing)
            self.maps[col] = np.log(event / nonevent).to_dict()
        return self

    def transform(self, x):
        return np.column_stack([self._keys(x, col).map(self.maps[col]).fillna(0.).to_numpy() for col in FEATURES])

def raw_logit(p):
    p = np.clip(np.asarray(p), 1e-6, 1-1e-6)
    return np.log(p/(1-p)).reshape(-1, 1)

@dataclass
class PDModel:
    name: str
    estimator: object
    woe: object = None
    calibrator: object = None

    def raw(self, df):
        x = Xframe(df)
        return self.estimator.predict_proba(self.woe.transform(x) if self.woe else x)[:, 1]

    def predict(self, df):
        p = self.raw(df)
        return self.calibrator.predict_proba(raw_logit(p))[:, 1] if self.calibrator is not None else p

    def calibrate(self, df, y):
        self.calibrator = LogisticRegression(C=1e6).fit(raw_logit(self.raw(df)), y)
        return self

    def explain(self, df):
        x = Xframe(df)
        if self.woe:
            values = self.woe.transform(x) * self.estimator.coef_[0]
            base = np.full(len(x), self.estimator.intercept_[0])
        else:
            shap = self.estimator.get_feature_importance(Pool(x, cat_features=CAT), type="ShapValues")
            values, base = shap[:, :-1], shap[:, -1]
        # Platt scaling is affine in the raw logit; preserve additive explanation.
        if self.calibrator is not None:
            scale = self.calibrator.coef_[0, 0]
            base = base*scale+self.calibrator.intercept_[0]
            values = values*scale
        return pd.DataFrame(values, columns=FEATURES, index=df.index).assign(base_logit=base)

def metrics(y, p):
    auc = roc_auc_score(y, p) if len(np.unique(y)) == 2 else None
    ks = None
    if auc is not None:
        fpr, tpr, _ = roc_curve(y, p)
        ks = float(np.max(tpr-fpr))
    return dict(n=len(y), default_rate=float(np.mean(y)), mean_pd=float(np.mean(p)),
                roc_auc=float(auc) if auc is not None else None, gini=float(2*auc-1) if auc is not None else None,
                ks=ks, brier=float(brier_score_loss(y,p)), log_loss=float(log_loss(y,p,labels=[0,1])))

def time_splits(df):
    d = df.copy()
    d[DATE] = pd.to_datetime(d[DATE], errors="raise")
    if d[DATE].isna().any() or d[TARGET].isna().any() or not set(d[TARGET].unique()) <= {0,1}:
        raise ValueError("Dates and known binary outcomes are required; unknown outcomes cannot be non-defaults")
    days = np.sort(d[DATE].dt.normalize().unique())
    if len(days) < 20:
        raise ValueError("Need at least 20 distinct issue days")
    cut = [days[int(len(days)*f)] for f in (.60,.75,.85)]
    masks = [d[DATE]<cut[0], (d[DATE]>=cut[0])&(d[DATE]<cut[1]),
             (d[DATE]>=cut[1])&(d[DATE]<cut[2]), d[DATE]>=cut[2]]
    parts = [d.loc[m].sort_values(DATE).reset_index(drop=True) for m in masks]
    for part in parts:
        if part[TARGET].nunique()!=2:
            raise ValueError("All four time cohorts must contain both outcomes")
    return parts

def train(df, *, seed=42, iterations=250):
    train_, selection, calibration, test = time_splits(df)
    x, y = Xframe(train_), train_[TARGET].to_numpy()
    woe = WoE().fit(x,y)
    lr = PDModel("woe_logistic", LogisticRegression(max_iter=1000).fit(woe.transform(x),y),woe)
    trials = []
    best = None
    for depth in (4,6,8):
        model = CatBoostClassifier(iterations=iterations,depth=depth,learning_rate=.07,loss_function="Logloss",
                                   random_seed=seed,thread_count=2,verbose=False,allow_writing_files=False)
        model.fit(x,y,cat_features=CAT,eval_set=(Xframe(selection), selection[TARGET]),early_stopping_rounds=30)
        wrapper = PDModel("catboost",model)
        score=metrics(selection[TARGET],wrapper.raw(selection))
        trials.append({"depth":depth,"iterations":model.tree_count_,**score})
        if best is None or score["roc_auc"] > best[0]:
            best=(score["roc_auc"],wrapper)
    models={m.name:m for m in (lr,best[1])}
    results={}
    for name,m in models.items():
        raw=m.raw(test)
        m.calibrate(calibration,calibration[TARGET])
        p=m.predict(test)
        groups=pd.cut(test.age,[0,30,45,60,120],right=False).astype(str)
        results[name]={"uncalibrated":metrics(test[TARGET],raw),"calibrated":metrics(test[TARGET],p),
                       "age_cohorts":{g:metrics(test.loc[groups==g,TARGET],p[groups==g])
                                      for g in groups.unique() if (groups==g).sum()>=30}}
    report={"splits": [{"n":len(p), "from":str(p[DATE].min().date()),"to":str(p[DATE].max().date())} for p in (train_,selection,calibration,test)],
            "catboost_trials":trials, "test":results}
    return models,report,test
