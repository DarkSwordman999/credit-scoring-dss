"""Portable ONNX research registry and CPU inference, no pickle or trainer imports."""
import hashlib,json,os,re,shutil,tempfile
from pathlib import Path
import numpy as np
import pandas as pd
import onnxruntime as ort
from .lifecycle import valid_version,write_lock,atomic_json,state,load_json,sha256
from .parity_contract import digest_string, number

ort.disable_telemetry_events()
NAME=re.compile(r"[A-Za-z0-9_.-]+[.]onnx\Z")
def _directory(root,v):
    p=Path(root)/valid_version(v)
    if p.is_symlink():raise ValueError("No version symlinks")
    return p
def _graph_path(root,name):
    if not isinstance(name,str) or not NAME.fullmatch(name):raise ValueError("Invalid graph filename")
    p=root/name
    if p.is_symlink():raise ValueError("No graph symlinks")
    return p
def inspect_portable(root,v,verify=True):
    p=_directory(root,v);mp=p/"manifest.json"
    if mp.is_symlink() or mp.stat().st_size>10*1024*1024:raise ValueError("Invalid manifest")
    m=load_json(mp)
    if m.get("version")!=v or m.get("format")!="onnx-research-v1" or m.get("production_eligible") is not False:
        raise ValueError("Unknown format or production eligibility")
    files,cols=m.get("files"),m.get("schema")
    if (not isinstance(files,dict) or not 1<=len(files)<=32 or not isinstance(cols,list)
            or not 1<=len(cols)<=2000 or any(not isinstance(c,str) or not c for c in cols)
            or len(set(cols))!=len(cols)):
        raise ValueError("Invalid schema/graph count")
    for name,file in files.items():
        q=_graph_path(p,name)
        if (not isinstance(file,dict) or type(file.get("bytes")) is not int
                or not 1<=file["bytes"]<=128*1024*1024 or not digest_string(file.get("sha256"))):
            raise ValueError("Invalid graph metadata")
        if verify and (q.stat().st_size!=file["bytes"] or sha256(q)!=file["sha256"]):raise ValueError("Graph digest mismatch")
    return m
def register_portable(root,v,export_dir,metadata):
    root=Path(root);destination=_directory(root,v);export_dir=Path(export_dir)
    with write_lock(root):
        if destination.exists():raise FileExistsError(destination)
        stage=Path(tempfile.mkdtemp(prefix=".register-",dir=root))
        try:
            candidate=stage/v;candidate.mkdir()
            files={}
            for name in metadata["files"]:
                src=_graph_path(export_dir,name);dst=_graph_path(candidate,name)
                shutil.copyfile(src,dst);files[name]={"bytes":dst.stat().st_size,"sha256":sha256(dst)}
            m={**metadata,"version":v,"files":files,"format":"onnx-research-v1","production_eligible":False,
               "runtime":{"onnxruntime":ort.__version__,"numpy":np.__version__,"pandas":pd.__version__}}
            atomic_json(candidate/"manifest.json",m)
            # Verify content and parse the graph in a staging directory before publishing the version.
            load_version(stage,v,m["domain"])
            os.rename(candidate,destination)
        finally:
            if stage.exists():shutil.rmtree(stage)
    return m
def promote(root,v,*,research=False):
    if not research:raise ValueError("Explicit --research promotion only")
    with write_lock(root):
        m=inspect_portable(root,v);load_version(root,v,m["domain"]);old=state(root);previous=old.get("active")
        if previous==v:return old
        if previous:
            prev=inspect_portable(root,previous,verify=False)
            if prev["schema"]!=m["schema"] or prev["domain"]!=m["domain"]:previous=None
        from .portable_ops import pointer
        s=pointer(old,m,previous,"legacy_research_promote",None)
        atomic_json(Path(root)/"active.json",s);return s
def rollback(root):
    with write_lock(root):
        old=state(root);v=old.get("previous")
        if not v:raise ValueError("No compatible previous graph version")
        m=inspect_portable(root,v);load_version(root,v,m["domain"])
        if m["schema"]!=old.get("schema") or m["domain"]!=old.get("domain"):raise ValueError("Incompatible previous")
        from .portable_ops import pointer
        s=pointer(old,m,old.get("active"),"legacy_research_rollback",None)
        atomic_json(Path(root)/"active.json",s);return s
def fingerprint(root):
    root=Path(root);s=state(root);parts=[json.dumps(s,sort_keys=True)]
    for v in (s.get("active"),s.get("previous")):
        if not v:continue
        p=_directory(root,v)
        try:
            m=inspect_portable(root,v,verify=False)
            for name in ["manifest.json",*m["files"]]:
                q=p/name
                try:st=q.stat();parts.append((str(q),st.st_size,st.st_mtime_ns,st.st_ino,q.is_symlink()))
                except OSError:parts.append((str(q),"missing"))
        except (ValueError,OSError,KeyError):parts.append((v,"invalid"))
    return tuple(parts)

class Graph:
    def __init__(self,blob,output,cols):
        options=ort.SessionOptions();options.intra_op_num_threads=2;options.inter_op_num_threads=1
        options.log_severity_level=3
        self.s=ort.InferenceSession(blob,options,providers=["CPUExecutionProvider"])
        inputs=self.s.get_inputs()
        if len(inputs)!=1 or inputs[0].type!="tensor(float)":raise ValueError("Unsupported graph input")
        if len(inputs[0].shape)!=2 or inputs[0].shape[1]!=len(cols):raise ValueError("Graph feature width mismatch")
        if output not in {o.name for o in self.s.get_outputs()}:raise ValueError("Unknown graph output")
        self.input=inputs[0].name;self.output=output;self.cols=cols
    def output_value(self,x):
        if not x.columns.is_unique or not set(self.cols)<=set(x.columns):
            raise ValueError("Missing or duplicate portable feature")
        try:
            with np.errstate(over="ignore",invalid="ignore"):
                a=x[self.cols].to_numpy(dtype=np.float32)
        except (OverflowError,TypeError,ValueError):
            raise ValueError("Invalid portable numeric input") from None
        if not len(a) or a.shape!=(len(x),len(self.cols)) or not np.isfinite(a).all():
            raise ValueError("Nonfinite or unrepresentable portable feature")
        r=np.asarray(self.s.run([self.output],{self.input:a})[0])
        if r.ndim<1 or len(r)!=len(x) or not np.isfinite(r).all():raise ValueError("Invalid graph prediction")
        return r
    def predict(self,x):return self.output_value(x).reshape(-1)
class CreditGraph:
    def __init__(self,graph,calibration):
        if calibration is not None and (not isinstance(calibration,dict) or
                set(calibration)!={"coef","intercept"} or any(not number(v) for v in calibration.values())):
            raise ValueError("Invalid calibration")
        self.graph=graph;self.calibration=calibration
    def raw(self,x):
        p=self.graph.output_value(x)
        if (p.ndim!=2 or p.shape!=(len(x),2) or not np.isfinite(p).all()
                or (p < -1e-6).any() or (p > 1+1e-6).any()
                or not np.allclose(p.sum(axis=1),1.,rtol=0.,atol=1e-5)):
            raise ValueError("Unexpected probability output")
        # Normal rounding deviations within the FP tolerance only.
        return np.clip(p[:,1].astype(float),0.,1.)
    def predict_proba(self,x):
        p=self.raw(x)
        if self.calibration:
            q=np.clip(p,1e-6,1-1e-6)
            with np.errstate(over="ignore",invalid="ignore"):
                z=self.calibration["intercept"]+self.calibration["coef"]*np.log(q/(1-q))
            if not np.isfinite(z).all():raise ValueError("Invalid calibrated logit")
            p=1/(1+np.exp(-np.clip(z,-700,700)))
        return np.column_stack((1-p,p))

class CreditBlendGraph:
    """Convex mixture of hash-verified, individually calibrated graphs."""
    def __init__(self,models,weights):
        w=np.asarray(weights,float)
        if not 1<=len(models)<=8 or w.shape!=(len(models),) or not np.isfinite(w).all() or (w<0).any() or abs(float(w.sum())-1)>1e-8:
            raise ValueError("Invalid ensemble weights")
        self.models=models;self.weights=w/w.sum()
    def predict_proba(self,x):
        p=np.column_stack([m.predict_proba(x)[:,1] for m in self.models])@self.weights
        if not np.isfinite(p).all():raise ValueError("Invalid ensemble prediction")
        return np.column_stack((1-p,p))

def load_version(root,v,expected_domain):
    m=inspect_portable(root,v)
    if m["domain"]!=expected_domain or m["runtime"]!={"onnxruntime":ort.__version__,"numpy":np.__version__,"pandas":pd.__version__}:raise ValueError("Domain/runtime mismatch")
    p=_directory(root,v);cols=m["schema"];spec=m["spec"]
    def graph(key):
        f=spec["graphs"][key];filename=f["file"]
        if filename not in m["files"]:raise ValueError("Unregistered graph")
        blob=_graph_path(p,filename).read_bytes()
        if hashlib.sha256(blob).hexdigest()!=m["files"][filename]["sha256"]:raise ValueError("Changed graph")
        return Graph(blob,f["output"],cols)
    if expected_domain=="credit-bki":
        if "ensemble" in spec:
            parts=spec["ensemble"]
            if not isinstance(parts,list) or not 1<=len(parts)<=8:raise ValueError("Invalid ensemble")
            model=CreditBlendGraph([CreditGraph(graph(part["graph"]),part["calibration"]) for part in parts],
                                   [part["weight"] for part in parts])
        else:model=CreditGraph(graph("classifier"),spec["calibration"])
        a={"model":model,"columns":cols,"domain":"bki",
           "reference":spec["reference"],"probability_ref":spec["probability_ref"],"selected":m["selection"]}
    elif expected_domain=="flower-tokyo":
        models={name:graph("point_"+name) for name in spec["weights"]}
        quantiles={float(q):graph("quantile_"+q) for q in spec["quantiles"]}
        a={"models":models,"quantiles":quantiles,"quantile_offsets":spec["offsets"],"selected":pd.DataFrame(spec["series"]),
           "features":cols,"ensemble_weights":spec["weights"],"selected_model":m["selection"],"reference":spec["reference"],"point_reference":spec["point_reference"]}
    else:raise ValueError("Unsupported domain")
    return a,m
def load_active(root,expected_domain):
    s=state(root)
    for v in (s.get("active"),s.get("previous")):
        if not v:continue
        try:
            a,m=load_version(root,v,expected_domain)
            if s.get("schema")!=m["schema"]:raise ValueError("Schema mismatch")
            return a,m,v!=s.get("active")
        except Exception:continue
    raise RuntimeError("No verified portable research graph")
def main():
    import argparse
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--root",type=Path,required=True)
    s=p.add_subparsers(dest="cmd",required=True);s.add_parser("status");s.add_parser("rollback")
    r=s.add_parser("promote");r.add_argument("--version",required=True);r.add_argument("--research",action="store_true")
    a=p.parse_args()
    result=state(a.root) if a.cmd=="status" else rollback(a.root) if a.cmd=="rollback" else promote(a.root,a.version,research=a.research)
    print(json.dumps(result,ensure_ascii=False,indent=2))
if __name__=="__main__":main()
