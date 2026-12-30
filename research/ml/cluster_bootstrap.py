"""Private paired bootstrap diagnostics on frozen predictions from a real holdout.

Clusters are anonymous, internal integer codes. No resamples or predictions leave
this module. This is not a model fitter, a selection criterion, or a release gate.
"""
from __future__ import annotations

import math

import numpy as np


SEED = 20261230
REPLICATES = 2000
MIN_CLUSTERS = 100
MIN_CLASS_CLUSTERS = 50
MIN_REPLICATE_CLASS_CLUSTERS = 20
MIN_VALID = 1800
# Conservative deterministic work bounds, defined before accessing outcomes.
MAX_RANK_WORK = 200_000_000  # rows * prediction vectors * replicates
MAX_SLOPE_WORK = 200_000_000  # unique PD groups * 60 iterations * replicates
MAX_SLOPE_STEPS = 60
NAMES = ("auc", "gini", "ks", "brier", "predicted_observed_ratio", "calibration_slope")


def bootstrap_config():
    """Exact predeclared protocol embedded in the hashed analysis plan."""
    return {"method":"paired_percentile_cluster_bootstrap", "unit":"applicant",
            "seed":SEED,"requested_replicates":REPLICATES,"min_valid_replicates":MIN_VALID,
            "min_cluster_support":MIN_CLUSTERS,"min_class_cluster_support":MIN_CLASS_CLUSTERS,
            "min_replicate_class_cluster_support":MIN_REPLICATE_CLASS_CLUSTERS,
            "max_rank_work":MAX_RANK_WORK,"max_slope_work":MAX_SLOPE_WORK,
            "slope_max_steps":MAX_SLOPE_STEPS, "percentiles":[2.5,97.5]}


def _slope(x, pos, neg):
    """Weighted diagnostic intercept + slope*logit(PD), not a recalibration."""
    n = pos + neg
    active = n > 0
    x, pos, neg, n = x[active], pos[active], neg[active], n[active]
    if len(x) < 2 or not (pos.sum() and neg.sum()):
        return None
    # Reject complete and quasi-separation (zero slope likelihood curvature).
    if max(x[pos > 0]) <= min(x[neg > 0]) or max(x[neg > 0]) <= min(x[pos > 0]):
        return None
    mean = float(np.average(x, weights=n))
    centered = x - mean
    scale = math.sqrt(float(np.average(centered**2, weights=n)))
    if scale < 1e-10:
        return None
    z = centered / scale
    a, b = math.log(pos.sum()/neg.sum()), 0.

    def loss(a, b):
        t = a+b*z
        return float(np.sum(n*np.logaddexp(0., t)-pos*t))

    for _ in range(MAX_SLOPE_STEPS):
        p = np.exp(-np.logaddexp(0., -(a+b*z)))
        h = n*p*(1-p)
        h00, h01, h11 = h.sum(), np.dot(h,z), np.dot(h,z*z)
        g = n*p-pos
        g0, g1 = g.sum(), np.dot(g,z)
        det = h00*h11-h01*h01
        if det <= 1e-12 or min(h00,h11) < 1e-8:
            return None
        da, db = (h11*g0-h01*g1)/det, (h00*g1-h01*g0)/det
        if max(abs(da),abs(db)) < 1e-7:
            if max(abs(a),abs(b)) > 40:
                return None
            value = float(b/scale)
            return value if math.isfinite(value) else None
        before = loss(a,b)
        step = 1.
        # Bound each line search deterministically, no pathological loops.
        for _ in range(27):
            if loss(a-step*da,b-step*db) <= before+1e-12:
                break
            step *= .5
        else:
            return None
        a, b = a-step*da, b-step*db
        if max(abs(a),abs(b)) > 60:
            return None
    return None


class _Prediction:
    def __init__(self, scores, probability, y):
        p = np.asarray(scores,dtype=float)
        if p.shape != y.shape or not np.isfinite(p).all():
            raise ValueError("Invalid frozen predictions")
        if probability and not np.all((0 <= p) & (p <= 1)):
            raise ValueError("Invalid frozen PD")
        self.probability = probability
        self.values, self.groups = np.unique(p, return_inverse=True)
        self.y = y
        self.p = p
        if probability:
            clipped = np.clip(self.values,1e-12,1-1e-12)
            self.logit = np.log(clipped/(1-clipped))
        self.n_groups = len(self.values)

    def evaluate(self, weights, do_slope):
        out = dict.fromkeys(NAMES)
        pos = np.bincount(self.groups, weights=weights*self.y, minlength=self.n_groups)
        neg = np.bincount(self.groups, weights=weights*(1-self.y), minlength=self.n_groups)
        np_, nn = pos.sum(), neg.sum()
        if not (np_ and nn):
            return out
        cum_neg = np.cumsum(neg)
        auc = float(np.dot(pos,cum_neg-.5*neg)/(np_*nn))
        out.update(auc=auc,gini=2*auc-1,
                   ks=float(np.max(np.abs(np.cumsum(pos)/np_-cum_neg/nn))))
        if self.probability:
            out.update(brier=float((np.dot(pos,(1-self.values)**2)+np.dot(neg,self.values**2))/(np_+nn)),
                       predicted_observed_ratio=float(np.dot(pos+neg,self.values)/np_),
                       calibration_slope=_slope(self.logit,pos,neg) if do_slope else None)
        return out


def _interval(values, point, fallback_reason):
    valid = np.array([v for v in values if v is not None and math.isfinite(v)],dtype=float)
    if point is None or len(valid) < MIN_VALID:
        return {"estimate":point,"ci95":None,"valid_replicates":int(len(valid)),
                "reason":fallback_reason or "insufficient_stable_replicates"}
    low, high = map(float,np.quantile(valid,[.025,.975]))
    return {"estimate":point,"ci95":[low,high],"valid_replicates":int(len(valid)),"reason":None}


def paired_cluster_intervals(y, applicant_codes, predictions):
    """Same applicant resample for every model, with row-level multiplicities.

    predictions maps "model/raw" or "model/calibrated" to (vector, is_PD).
    Applicant IDs must already be represented by private integer codes.
    """
    y = np.asarray(y)
    codes = np.asarray(applicant_codes)
    if (y.ndim != 1 or not len(y) or codes.shape != y.shape or codes.dtype.kind not in "iu"
            or np.any(codes < 0) or not np.isin(y,[0,1]).all()):
        raise ValueError("Invalid private holdout cluster contract")
    y = y.astype(int)
    _, clusters = np.unique(codes,return_inverse=True)
    n = int(clusters.max())+1
    pos_cluster = np.bincount(clusters,weights=y)>0
    neg_cluster = np.bincount(clusters,weights=1-y)>0
    series = {name:_Prediction(p,prob,y) for name,(p,prob) in sorted(predictions.items())}
    pairs = [(name, "expert_card/"+name.split("/")[-1]) for name in series
              if not name.startswith("expert_card/") and "expert_card/"+name.split("/")[-1] in series]
    support = (n >= MIN_CLUSTERS and pos_cluster.sum() >= MIN_CLASS_CLUSTERS
                and neg_cluster.sum() >= MIN_CLASS_CLUSTERS)
    run_rank = support and len(y)*len(series)*REPLICATES <= MAX_RANK_WORK
    do_slope = run_rank and (sum(s.n_groups for s in series.values() if s.probability)
                            *MAX_SLOPE_STEPS*REPLICATES <= MAX_SLOPE_WORK)
    reason = (None if run_rank else "insufficient_independent_cluster_support" if not support
              else "predeclared_rank_work_limit")
    labels = {**bootstrap_config(), "estimand":"application_weighted",
              "status":"evaluated" if run_rank else reason,
              "completed_replicates":0,"models":{},"paired_delta_vs_expert":{}}
    # Avoid exposing counts of very small applicant groups.
    if support:
        labels["applicant_clusters"] = n
    unit_weights = np.ones(len(y))
    points = {k:s.evaluate(unit_weights,do_slope) for k,s in series.items()} if run_rank else {
        k:dict.fromkeys(NAMES) for k in series}
    values = {k:{m:[] for m in NAMES} for k in series}
    delta = {k:{m:[] for m in NAMES} for k,_ in pairs}
    rng = np.random.default_rng(SEED)
    for _ in range(REPLICATES if run_rank else 0):
        draws = rng.integers(0,n,size=n)
        multiplicities = np.bincount(draws,minlength=n)
        present = multiplicities>0
        if min(np.sum(pos_cluster & present),np.sum(neg_cluster & present)) < MIN_REPLICATE_CLASS_CLUSTERS:
            continue
        labels["completed_replicates"] += 1
        weights = multiplicities[clusters]
        fit = {k:s.evaluate(weights,do_slope) for k,s in series.items()}
        for k,r in fit.items():
            for m,v in r.items():
                values[k][m].append(v)
        for k,ref in pairs:
            for m in NAMES:
                a,b = fit[k][m],fit[ref][m]
                delta[k][m].append(a-b if a is not None and b is not None else None)

    def metric_reason(k,m,ref=None):
        if reason:
            return reason
        if m in ("brier","predicted_observed_ratio","calibration_slope") and (
                not series[k].probability or ref is not None and not series[ref].probability):
            return "not_probability"
        if m == "calibration_slope" and not do_slope:
            return "predeclared_slope_work_limit"
        return None

    for k in series:
        labels["models"][k] = {m:_interval(values[k][m],points[k][m],metric_reason(k,m)) for m in NAMES}
    for k,ref in pairs:
        intervals = {}
        for m in NAMES:
            a,b = points[k][m],points[ref][m]
            intervals[m] = _interval(delta[k][m],a-b if a is not None and b is not None else None,
                                     metric_reason(k,m,ref))
        labels["paired_delta_vs_expert"][k] = {"reference":ref, "direction":"candidate_minus_expert",
                                                 "metrics":intervals}
    return labels
