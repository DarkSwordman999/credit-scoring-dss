"""Offline export of trusted BKI model + one compatible comparator; parity on real held-out rows."""
import argparse,copy,json,tempfile
from pathlib import Path
import joblib
import numpy as np
import pandas as pd
import onnxmltools
from onnxmltools.convert.common.data_types import FloatTensorType
from skl2onnx import convert_sklearn
from .portable import Graph,CreditGraph,CreditBlendGraph,register_portable,promote
from .quality import scores
from .lifecycle import sha256,load_json,atomic_json

def convert_wrapper(wrapper,cols):
    est=wrapper.estimator
    from lightgbm import LGBMClassifier
    from xgboost import XGBClassifier
    if isinstance(est,LGBMClassifier):
        graph=onnxmltools.convert_lightgbm(est,initial_types=[("features",FloatTensorType([None,len(cols)]))],target_opset=15,zipmap=False)
    elif isinstance(est,XGBClassifier):
        clone=copy.deepcopy(est);clone.get_booster().feature_names=[f"f{i}" for i in range(len(cols))]
        graph=onnxmltools.convert_xgboost(clone,initial_types=[("features",FloatTensorType([None,len(cols)]))],target_opset=15)
    else:
        from skl2onnx.common.data_types import FloatTensorType as SkFloatTensorType
        graph=convert_sklearn(est,initial_types=[("features",SkFloatTensorType([None,len(cols)]))],options={id(est):{"zipmap":False}},target_opset=15)
    blob=graph.SerializeToString();output="probabilities"
    if output not in {o.name for o in graph.graph.output}:raise ValueError("No dense class probability output")
    calibration=None if wrapper.calibrator is None else {"coef":float(wrapper.calibrator.coef_[0,0]),"intercept":float(wrapper.calibrator.intercept_[0])}
    return blob,output,calibration

def export_one(path,test,root,v,out):
    artifact=joblib.load(path);cols=artifact["columns"];wrapper=artifact["model"]
    if artifact["domain"]!="bki":raise ValueError("Only numeric ODS BKI export")
    graphs={};blobs={};spec={}
    if hasattr(wrapper,"models") and hasattr(wrapper,"weights"):
        parts=[];models=[]
        for i,(component,weight) in enumerate(zip(wrapper.models,wrapper.weights,strict=True)):
            key=f"component_{i}";file=key+".onnx"
            if component.columns!=cols:raise ValueError("Ensemble component schema mismatch")
            blob,output,calibration=convert_wrapper(component,cols)
            blobs[file]=blob;graphs[key]={"file":file,"output":output}
            parts.append({"graph":key,"calibration":calibration,"weight":float(weight)})
            models.append(CreditGraph(Graph(blob,output,cols),calibration))
        portable=CreditBlendGraph(models,[p["weight"] for p in parts]);spec["ensemble"]=parts
    else:
        blob,output,calibration=convert_wrapper(wrapper,cols)
        blobs["classifier.onnx"]=blob;graphs["classifier"]={"file":"classifier.onnx","output":output}
        portable=CreditGraph(Graph(blob,output,cols),calibration);spec["calibration"]=calibration
    original=[];pred=[]
    for i in range(0,len(test),1024):
        z=test.iloc[i:i+1024][cols]
        original.extend(wrapper.predict_proba(z)[:,1]);pred.extend(portable.predict_proba(z)[:,1])
    y=test.flag.to_numpy();original=np.array(original);pred=np.array(pred)
    parity={"n":len(test),"max_abs_probability":float(abs(original-pred).max()),"mean_abs_probability":float(abs(original-pred).mean()),
            "original_metrics":scores(y,original),"onnx_metrics":scores(y,pred)}
    if parity["max_abs_probability"]>2e-5 or abs(parity["original_metrics"]["auc"]-parity["onnx_metrics"]["auc"])>1e-4:
        raise ValueError(f"Parity gate failed: {parity}")
    m=load_json(path.with_name("metadata.json"))
    m={**m,"source_model_sha256":sha256(path),"metrics":parity["onnx_metrics"],"parity":parity,"files":{name:{} for name in blobs},
       "spec":{**spec,"graphs":graphs,"reference":artifact["reference"],"probability_ref":artifact["probability_ref"]}}
    with tempfile.TemporaryDirectory() as tmp:
        for name,blob in blobs.items():Path(tmp,name).write_bytes(blob)
        register_portable(root,v,tmp,m)
    out.mkdir(parents=True,exist_ok=True);atomic_json(out/(v+".json"),parity)
    print(v,parity,flush=True)
def main():
    p=argparse.ArgumentParser(description=__doc__)
    for name in ("active","fallback","test","root","output"):p.add_argument("--"+name,type=Path,required=True)
    p.add_argument("--version",required=True);p.add_argument("--previous-version",required=True)
    a=p.parse_args()
    # Read only actual held-out IDs, exclude all training and calibration.
    t=pd.read_parquet(a.test,filters=[("id",">=",2550000)])
    if len(t)==0 or t.index.min()<2550000 or not t.flag.isin([0,1]).all():raise ValueError("Expected labelled final test")
    export_one(a.fallback,t,a.root,a.previous_version,a.output)
    export_one(a.active,t,a.root,a.version,a.output)
    promote(a.root,a.previous_version,research=True);promote(a.root,a.version,research=True)
if __name__=="__main__":main()
