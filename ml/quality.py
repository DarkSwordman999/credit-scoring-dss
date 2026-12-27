"""Binary research metrics without loading training libraries."""
import numpy as np

def scores(y,p):
    y=np.asarray(y,dtype=int);p=np.asarray(p,float)
    if len(y)!=len(p) or not np.isin(y,[0,1]).all() or len(np.unique(y))!=2 or not np.isfinite(p).all() or not ((p>=0)&(p<=1)).all():raise ValueError("Both observed outcome classes and finite aligned probabilities required")
    # Sort descending and evaluate only at unique thresholds to account for ties.
    order=np.argsort(-p,kind="stable");ys=y[order];ps=p[order]
    ends=np.r_[np.where(np.diff(ps)!=0)[0],len(ps)-1]
    tp=np.cumsum(ys)[ends];fp=np.cumsum(1-ys)[ends]
    tpr=np.r_[0.,tp/y.sum()];fpr=np.r_[0.,fp/(len(y)-y.sum())]
    auc=float(np.sum(np.diff(fpr)*(tpr[1:]+tpr[:-1])/2))
    precision=tp/(tp+fp)
    ap=float(np.sum(np.diff(tpr)*precision))
    prob=np.clip(p,1e-15,1-1e-15)
    return {"auc":auc,"gini":2*auc-1,"ks":float(np.max(tpr-fpr)),"pr_auc":ap,"brier":float(np.mean((p-y)**2)),
            "log_loss":float(-np.mean(y*np.log(prob)+(1-y)*np.log1p(-prob))),"mean_pd":float(p.mean()),"observed_default":float(y.mean())}
def outcome_curve(y,p):
    y=np.asarray(y,dtype=int);p=np.asarray(p,float);order=np.argsort(p,kind="stable");result=[]
    for rate in (.5,.7,.9,1.):
        n=max(1,int(len(y)*rate));events=int(y[order[:n]].sum())
        result.append({"acceptance_fraction":n/len(y),"accepted":n,"observed_default_events":events,
                       "observed_default_rate":events/n,"reject_default_events":int(y.sum()-events),"random_expected_events":float(y.mean()*n)})
    return result
