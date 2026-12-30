"""Technical validation fixtures, not a model or portfolio performance experiment."""
from datetime import datetime, timezone, timedelta
import json
from types import SimpleNamespace
import hashlib
import subprocess
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
pytest.importorskip("onnxruntime")

from ml import portable, release_gate
from ml.parity_contract import valid_parity, validate_export_plan, expected_parity_ids
from ml.lifecycle import atomic_json,sha256

NOW=datetime(2026,12,30,12,tzinfo=timezone.utc)


def parity():
    return {"n":10,"holdout_sha256":"a"*64,"complete_frozen_holdout_verified":True,
            "max_abs_probability":1e-6,"mean_abs_probability":1e-7,
            "original_metrics":{"auc":.7},"onnx_metrics":{"auc":.700001}}


@pytest.mark.parametrize("change",[
    {"max_abs_probability":float("nan")},{"max_abs_probability":1.0},
    {"mean_abs_probability":-1.0},{"n":0},{"n":True},{"holdout_sha256":""},
    {"complete_frozen_holdout_verified":False},{"onnx_metrics":{"auc":.8}},
])
def test_parity_rejects_missing_or_invalid_evidence(change):
    assert valid_parity(parity())
    assert not valid_parity({**parity(),**change})


def registry(tmp_path,rights=False):
    v=tmp_path/"v1";v.mkdir()
    data=b"not a graph";(v/"graph.onnx").write_bytes(data)
    m={"version":"v1","format":"onnx-research-v1","production_eligible":False,
       "domain":"credit-bki","schema":["x"],"selection":"fixture","metrics":{"auc":.7},
       "files":{"graph.onnx":{"bytes":len(data),"sha256":hashlib.sha256(data).hexdigest()}},
       "runtime":{"onnxruntime":portable.ort.__version__,"numpy":np.__version__,"pandas":pd.__version__},
       "spec":{"graphs":{"classifier":{"file":"graph.onnx","output":"probability"}},"calibration":None,
               "reference":{},"probability_ref":{}}}
    if rights:
        m.update(research_use_authorized=True,rights_reference="fixture",rights_verified_by="fixture",parity=parity())
    atomic_json(v/"manifest.json",m)
    atomic_json(tmp_path/"active.json",{"active":"v1"})
    return v


def audit(tmp_path,stamp=NOW):
    p=tmp_path/"audit.json"
    atomic_json(p,{"checked_utc":stamp.isoformat(),"lock_sha256":sha256(release_gate.LOCK_ROOT/"requirements-portable-linux.lock"),
                   "vulnerabilities":[]})
    return p


def test_gate_refuses_missing_rights_and_parity_without_loading_graph(tmp_path,monkeypatch):
    registry(tmp_path)
    monkeypatch.setattr(portable,"load_version",lambda *a:pytest.fail("unattested graph loaded"))
    result=release_gate.evaluate(tmp_path,audit_report=audit(tmp_path),now=NOW)
    assert not result["research_usable"] and not result["production_eligible"]
    assert any("permission" in x for x in result["blockers"])
    assert any("parity evidence" in x for x in result["blockers"])


def test_gate_checks_executability_even_when_bytes_match(tmp_path):
    registry(tmp_path,True)
    result=release_gate.evaluate(tmp_path,audit_report=audit(tmp_path),now=NOW)
    assert not result["research_usable"] and not result["production_eligible"]
    assert "portable graph cannot be loaded in the exact runtime" in result["blockers"]


def test_gate_audit_time_and_absolute_lock(tmp_path,monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert release_gate._audit_blockers(audit(tmp_path),True,NOW)==[]
    for ts in (NOW-timedelta(days=8),NOW+timedelta(days=1)):
        assert "fresh dependency" in " ".join(release_gate._audit_blockers(audit(tmp_path,ts),True,NOW))
    p=audit(tmp_path);bad=json.loads(p.read_text());bad["lock_sha256"]="b"*64;atomic_json(p,bad)
    assert "lock" in " ".join(release_gate._audit_blockers(p,True,NOW))


def test_gate_malformed_manifest_fails_closed(tmp_path):
    v=registry(tmp_path)
    path=v/"manifest.json";m=json.loads(path.read_text());m["metrics"]={"auc":"invalid"};atomic_json(path,m)
    r=release_gate.evaluate(tmp_path,now=NOW)
    assert not r["research_usable"] and not r["production_eligible"]
    assert "artifact verification failed" in r["blockers"]


class EchoSession:
    def run(self,outputs,feed):
        return [feed["x"]]


@pytest.mark.parametrize("frame",[pd.DataFrame({"x":[float("inf")]}),pd.DataFrame({"x":[1e100]}),
                                   pd.DataFrame({"y":[1]}),pd.DataFrame([[1,2]],columns=["x","x"]),
                                   pd.DataFrame({"x":[float("nan")]})])
def test_graph_rejects_missing_or_unrepresentable_before_runtime(frame):
    g=portable.Graph.__new__(portable.Graph);g.cols=["x"];g.input="x";g.output="y";g.s=EchoSession()
    with pytest.raises(ValueError):
        g.output_value(frame)
    assert g.output_value(pd.DataFrame({"x":[1]})).item()==1.


@pytest.mark.parametrize("output",[[[-.2,1.2]],[[.3,.3]],[[float("nan"),.4]],[[.3,.4,.3]]])
def test_credit_graph_rejects_invalid_probability_not_clip(output):
    g=SimpleNamespace(output_value=lambda x:np.asarray(output))
    with pytest.raises(ValueError):
        portable.CreditGraph(g,None).raw([0])


def test_credit_graph_preserves_valid_boundaries_and_calibration():
    for value in (0.,.5,1.):
        g=SimpleNamespace(output_value=lambda x:np.asarray([[1.-value,value]]))
        assert portable.CreditGraph(g,None).predict_proba([0])[0,1]==value
        assert np.isfinite(portable.CreditGraph(g,{"coef":1.,"intercept":0.}).predict_proba([0])).all()
        with pytest.raises(ValueError):
            portable.CreditGraph(g,{"coef":float("nan"),"intercept":0.})

def export_plan():
    return {"schema_version":1,"research_use_authorized":True,"rights_reference":"fixture",
            "rights_verified_by":"fixture","trusted_local_artifacts_verified":True,
            "complete_frozen_holdout_verified":True,
            "parquet_sha256":"a"*64,"active_model_sha256":"b"*64,"fallback_model_sha256":"c"*64,
            "cohort":{"start":2550000,"end":3000000,"step":100,"remainder":7,"expected_n":4500}}


def test_exact_parity_cohort_contract_no_retraining():
    c=validate_export_plan(export_plan())
    ids=np.arange(2550007,3000000,100)
    # Index arithmetic and binary markers only, not observed loan rows.
    markers=np.tile([0,1],len(ids)//2)
    expected_parity_ids(c,ids,markers)
    for wrong in (ids[:-1], np.r_[ids[1:],ids[-1]], np.r_[2550000,ids[1:]], np.r_[ids[:-1],3000007]):
        with pytest.raises(ValueError):
            expected_parity_ids(c,wrong,markers[:len(wrong)])


def test_export_cli_denied_before_private_file_reads(tmp_path):
    p=tmp_path/"authorization.json";atomic_json(p,{"research_use_authorized":False})
    cmd=[sys.executable,"-m","ml.export_portable","--authorization",str(p),
         "--expected-authorization-sha256",sha256(p),"--version","v1","--previous-version","v0",
         "--active",str(tmp_path/"absent.joblib"),"--fallback",str(tmp_path/"absent.joblib"),
         "--test",str(tmp_path/"absent.parquet"),"--root",str(tmp_path/"registry"),"--output",str(tmp_path/"out")]
    denied=subprocess.run(cmd,cwd=Path(__file__).resolve().parents[2],capture_output=True,text=True)
    assert denied.returncode!=0
    assert "Written authorization" in denied.stderr
    assert "FileNotFoundError" not in denied.stderr
    assert not (tmp_path/"registry").exists()


def test_research_api_validated_rejects_float32_out_of_range():
    from ml.serve import validated
    artifact={"columns":["x"],"domain":"bki"}
    for x in (10**500,1e100,float("inf"),float("nan"),None):
        with pytest.raises(ValueError):
            validated([{"x":x}],artifact)
    assert validated([{"x":1.}],artifact).iloc[0,0]==1.
