"""Larger ODS research cohort; no unseen calendar or loan-horizon claims."""
import argparse,gc,json
from pathlib import Path
import numpy as np
import pandas as pd
import pyarrow.parquet as pq
from .bki_data import COLUMNS,EXTRA,aggregate_sequence,extract_archive
from .lifecycle import atomic_json,sha256

TRAIN_RESIDUES=(5,7,9)
TEST_RESIDUE=8
TRAIN_END=1_800_000
VALID_END=2_250_000
CAL_END=2_550_000
def masks(ids):
    residue=ids%10
    dev=np.isin(residue,TRAIN_RESIDUES)
    return {
        "train":dev&(ids<TRAIN_END),
        "validation":dev&(ids>=TRAIN_END)&(ids<VALID_END),
        "calibration":dev&(ids>=VALID_END)&(ids<CAL_END),
        "test":(residue==TEST_RESIDUE)&(ids>=CAL_END),
    }

def prepare(archive,work):
    work.mkdir(parents=True,exist_ok=False)
    directory=work/"source";extract_archive(archive,directory)
    target=pd.read_csv(directory/"train_target.csv").set_index("id")
    if target.index.duplicated().any() or not target.flag.isin([0,1]).all():raise ValueError("Invalid source labels")
    selected=set(target.index[np.logical_or.reduce(list(masks(target.index.to_numpy()).values()))])
    seen=set();columns=set();files=[];nproducts=0
    for i,p in enumerate(sorted(directory.glob("train_data_*.pq"))):
        d=pq.read_table(p,columns=COLUMNS+EXTRA).to_pandas()
        take=np.logical_or.reduce(list(masks(d.id.to_numpy()).values()))
        d=d.loc[take];nproducts+=len(d)
        x=aggregate_sequence(d)
        keys=set(x.index)
        if seen&keys:raise ValueError("Application crosses source partitions")
        seen.update(keys);columns.update(x.columns)
        x=x.join(target.flag)
        path=work/f"features-{i:02d}.parquet";x.to_parquet(path,compression="zstd");files.append(path.name)
        print(p.name,len(d),len(x),len(x.columns),flush=True);del d,x;gc.collect()
    if seen!=selected:raise ValueError("Incomplete selected population")
    atomic_json(work/"manifest.json",{"files":files,"columns":sorted(columns),"source_sha256":sha256(archive),
        "applications":len(seen),"credit_products":nproducts,"train_residues":list(TRAIN_RESIDUES),"test_residue":TEST_RESIDUE,
        "bounds":[TRAIN_END,VALID_END,CAL_END],"source_label":"ODS flag, calendar and exact horizon unverified"})
    print("prepared",len(seen),nproducts,len(columns),flush=True)

def rank(work,manifest,limit=650):
    """Streaming correlation on initial residue-5 training observations only."""
    columns=manifest["columns"];s=np.zeros(len(columns));ss=np.zeros(len(columns));event_sum=np.zeros(len(columns));n=events=0
    for f in manifest["files"]:
        d=pd.read_parquet(work/f);take=masks(d.index.to_numpy())["train"]&(d.index.to_numpy()%10==5)
        x=d.loc[take].reindex(columns=columns,fill_value=0).to_numpy(np.float32)
        y=d.loc[take,"flag"].to_numpy(dtype=bool)
        n+=len(y);events+=int(y.sum())
        for start in range(0,len(columns),64):
            block=x[:,start:start+64].astype(np.float64);k=slice(start,start+block.shape[1])
            s[k]+=block.sum(axis=0);ss[k]+=(block**2).sum(axis=0);event_sum[k]+=block[y].sum(axis=0)
        del x,d;gc.collect()
    if not 0<events<n:raise ValueError("Initial training classes required")
    sd=np.sqrt(np.maximum(0,ss/n-(s/n)**2))
    diff=np.abs(event_sum/events-(s-event_sum)/(n-events))
    score=np.divide(diff,sd,out=np.zeros_like(diff),where=sd>0)
    return [c for c,v in sorted(zip(columns,score),key=lambda p:(-p[1],p[0]))[:limit] if v>0]

def load_parts(work,manifest,columns):
    """Read only frozen ranked columns, allocate exact float32 arrays by cohort."""
    from collections import defaultdict
    counts=defaultdict(int)
    for f in manifest["files"]:
        d=pd.read_parquet(work/f,columns=["flag"])
        for k,m in masks(d.index.to_numpy()).items():counts[k]+=int(m.sum())
    parts={k:(np.empty((n,len(columns)),np.float32),np.empty(n,np.int8),np.empty(n,np.int64)) for k,n in counts.items()}
    offsets=defaultdict(int)
    for f in manifest["files"]:
        path=work/f
        available=set(pq.ParquetFile(path).schema_arrow.names)
        d=pd.read_parquet(path,columns=[c for c in columns if c in available]+["flag"])
        for k,m in masks(d.index.to_numpy()).items():
            n=int(m.sum());a=offsets[k];b=a+n
            x,y,ids=parts[k]
            x[a:b]=d.loc[m].reindex(columns=columns,fill_value=0).to_numpy(np.float32)
            y[a:b]=d.loc[m,"flag"].to_numpy(np.int8);ids[a:b]=d.index.to_numpy()[m];offsets[k]=b
        del d;gc.collect()
    return parts

def frozen(work,registry,output):
    """Predict strictly the untouched cohort using a verified previous ONNX graph."""
    from .portable import load_version
    artifact,meta=load_version(registry,"bki-sequence-blend-onnx-v2","credit-bki")
    manifest=json.loads((work/"manifest.json").read_text())
    cols=artifact["columns"];keys=[];probs=[]
    for f in manifest["files"]:
        path=work/f
        available=set(pq.ParquetFile(path).schema_arrow.names)
        missing=set(cols)-available
        if any("_code_" not in k and not k.startswith("latest_") for k in missing):raise ValueError("Missing numeric aggregate")
        # No outcome column required for frozen prediction.
        d=pd.read_parquet(path,columns=[k for k in cols if k in available])
        take=masks(d.index.to_numpy())["test"]
        if take.any():
            d=d.loc[take].reindex(columns=cols,fill_value=0)
            keys.append(d.index.to_numpy())
            probs.append(artifact["model"].predict_proba(d)[:,1])
    ids=np.concatenate(keys);p=np.concatenate(probs)
    if len(ids)!=45000 or len(np.unique(ids))!=len(ids) or not np.all(ids%10==TEST_RESIDUE):
        raise ValueError("Wrong frozen holdout")
    np.save(output,np.column_stack([ids,p]),allow_pickle=False)
    print("Frozen",meta["version"],len(ids),flush=True)

def train(work,output,frozen_pred=None):
    import joblib
    from sklearn.linear_model import LogisticRegression
    from xgboost import XGBClassifier
    from .quality import scores,outcome_curve
    from .real_models import clipped_logit
    manifest=json.loads((work/"manifest.json").read_text())
    columns=rank(work,manifest)
    parts=load_parts(work,manifest,columns)
    a,ya,ia=parts["train"];v,yv,iv=parts["validation"];c,yc,ic=parts["calibration"];t,yt,it=parts["test"]
    # Holdout labels must only be used after selection/refit/calibration.
    small=ia%10==5
    def make(depth,rounds,early=False):
        return XGBClassifier(n_estimators=rounds,max_depth=depth,learning_rate=.055,min_child_weight=20,
            colsample_bytree=.85,subsample=.9,reg_lambda=10,tree_method="hist",max_bin=63,n_jobs=6,
            random_state=42,eval_metric="auc",**({"early_stopping_rounds":25} if early else {}))
    validation={}
    for depth in (5,7):
        model=make(depth,350,True);model.fit(a,ya,eval_set=[(v,yv)],verbose=False)
        p=model.predict_proba(v)[:,1];validation[str(depth)]={"rounds":model.best_iteration+1,**scores(yv,p)}
        print("validation",depth,validation[str(depth)],flush=True);del model,p;gc.collect()
    winner=max(validation,key=lambda k:validation[k]["auc"]);depth=int(winner);rounds=validation[winner]["rounds"]
    print("freeze",depth,rounds,flush=True)
    # Same frozen parameters/features, only cohort size differs. Comparator also trained before holdout.
    final={}
    for name in ("small","scaled"):
        if name=="small":
            mask=iv%10==5;train_x=np.concatenate((a[small],v[mask]));train_y=np.concatenate((ya[small],yv[mask]))
        else:
            train_x=np.concatenate((a,v));train_y=np.concatenate((ya,yv))
        model=make(depth,rounds);model.fit(train_x,train_y);n=len(train_y);del train_x,train_y;gc.collect()
        p=model.predict_proba(c)[:,1]
        cal=LogisticRegression(C=1e6,max_iter=500).fit(clipped_logit(p),yc)
        final[name]=(model,cal,n)
        print("fitted",name,n,flush=True)
    result={};pred={}
    for name,(model,cal,n) in final.items():
        p=cal.predict_proba(clipped_logit(model.predict_proba(t)[:,1]))[:,1]
        pred[name]=p;result[name]={"training_n":n,**scores(yt,p)}
    if frozen_pred is not None:
        previous=np.load(frozen_pred,allow_pickle=False)
        if previous.shape!=(len(it),2) or not np.array_equal(previous[:,0],it):raise ValueError("Frozen cohort mismatch")
        pred["frozen_stage7"]=previous[:,1];result["frozen_stage7"]=scores(yt,previous[:,1])
    # Stratified paired bootstrap reflects sampling noise, not calendar or population drift.
    rng=np.random.default_rng(42);groups=[np.flatnonzero(yt==i) for i in (0,1)];deltas={k:[] for k in pred if k!="scaled"}
    from sklearn.metrics import roc_auc_score
    for _ in range(150):
        take=np.concatenate([rng.choice(g,len(g),replace=True) for g in groups])
        auc=roc_auc_score(yt[take],pred["scaled"][take])
        for k,values in deltas.items():values.append(auc-roc_auc_score(yt[take],pred[k][take]))
    report={"source":manifest,"feature_count":len(columns),"partition_sizes":{k:len(p[1]) for k,p in parts.items()},
            "test_events":int(yt.sum()),"validation":validation,"selected_depth":depth,"selected_rounds":rounds,
            "test":result,"paired_delta_auc_ci95":{k:np.quantile(v,[.025,.975]).tolist() for k,v in deltas.items()},
            "frozen_prediction_sha256":sha256(frozen_pred) if frozen_pred is not None else None,
            "scaled_ranking":outcome_curve(yt,pred["scaled"]),"limitations":["real ODS competition flag; exact horizon and calendar unverified",
                "ID order is a proxy; does not establish true out-of-time validation","research only; no lending decisions"]}
    output.mkdir(parents=True,exist_ok=False)
    atomic_json(output/"metrics.json",report)
    for name,(model,cal,_) in final.items():
        joblib.dump({"model":model,"calibrator":cal,"columns":columns,"research_only":True},output/(name+".joblib"),compress=3)
    print("FINAL",result,report["paired_delta_auc_ci95"],flush=True)

def main():
    p=argparse.ArgumentParser(description=__doc__);sub=p.add_subparsers(dest="cmd",required=True)
    q=sub.add_parser("prepare");q.add_argument("--archive",required=True,type=Path);q.add_argument("--work",required=True,type=Path)
    q=sub.add_parser("train");q.add_argument("--work",required=True,type=Path);q.add_argument("--output",required=True,type=Path);q.add_argument("--frozen-pred",type=Path)
    q=sub.add_parser("frozen");q.add_argument("--work",required=True,type=Path);q.add_argument("--registry",required=True,type=Path);q.add_argument("--output",required=True,type=Path)
    a=p.parse_args()
    if a.cmd=="prepare":prepare(a.archive,a.work)
    elif a.cmd=="frozen":frozen(a.work,a.registry,a.output)
    else:train(a.work,a.output,a.frozen_pred)
if __name__=="__main__":main()
