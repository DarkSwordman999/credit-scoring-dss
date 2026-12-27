"""Integration with actual trained artifacts and genuinely observed ODS/Bondora rows."""
import os
from pathlib import Path
import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient
from ml.lifecycle import register,promote,rollback,state,load_json,load_active
from ml.serve import create_app
from ml.bondora_data import read
KEY="local-research-test-key-123"
HEADERS={"X-ML-Key":KEY}
@pytest.fixture(params=["bki","bondora"])
def real(request,tmp_path):
    kind=request.param
    path=os.environ.get("CREDIT_"+kind.upper()+"_MODEL")
    data=os.environ.get("CREDIT_"+kind.upper()+"_DATA")
    if not path or not data:pytest.skip("Set real artifact and real data paths")
    src=Path(path);meta=load_json(src.with_name("metadata.json"));root=tmp_path/"registry"
    register(root,"v1",src,meta);promote(root,"v1",research=True)
    artifact,m,_=load_active(root,"credit-"+kind)
    d=pd.read_parquet(data) if kind=="bki" else read(data)
    if kind=="bki":
        t=d[d.index>=2550000].head(1000)
        x=t[artifact["columns"]];y=t.flag
    else:
        t=d[(d.loan_issued_at>="2025-10-01")&d.has_default_within_12_months.isin([0,1])].head(1000)
        x=t[artifact["columns"]];y=t.has_default_within_12_months
    rows=x.astype(object).where(x.notna(),None).to_dict("records")
    return kind,root,src,meta,rows,y.astype(int).tolist()

def test_registry_verify_fallback_and_rollback(real):
    kind,root,src,meta,*_=real
    with pytest.raises(ValueError):promote(root,"v1")
    with pytest.raises(FileExistsError):register(root,"v1",src,meta)
    register(root,"v2",src,meta);promote(root,"v2",research=True)
    assert state(root)["previous"]=="v1"
    with (root/"v2"/"model.joblib").open("ab") as f:f.write(b"corruption-test")
    _,m,fallback=load_active(root,"credit-"+kind);assert m["version"]=="v1" and fallback
    assert rollback(root)["active"]=="v1"
    with pytest.raises(ValueError):inspect_invalid(root)
def inspect_invalid(root):
    from ml.lifecycle import inspect
    inspect(root,"../escape")

def test_actual_api_and_explanation(real):
    kind,root,_,_,rows,y=real
    cli=TestClient(create_app(root,kind,KEY))
    assert cli.get("/health").status_code==200
    assert cli.post("/v1/predict",json={"rows":rows[:1]}).status_code==401
    r=cli.post("/v1/predict",headers=HEADERS,json={"rows":rows[:2],"explain":True})
    assert r.status_code==200,r.text
    value=r.json();assert value["research_only"] and value["decision"] is None
    e=value["explanation"]
    if e["method"]=="native TreeSHAP":
        total=e["baseline_logit"]+sum(x["logit_delta"] for x in e["contributions"])+e["other_contribution"]
        assert np.isclose(total,e["raw_logit"],atol=1e-8)
        assert np.isclose(value["source_probability"][0],e["source_probability"])
    else:
        total=e["baseline_probability"]+sum(x["probability_delta"] for x in e["contributions"])+e["other_contribution"]
        assert np.isclose(total,e["probability"],atol=1e-8)
        assert np.isclose(value["source_probability"][0],e["probability"])
    bad={**rows[0],"unexpected_id":123}
    assert cli.post("/v1/predict",headers=HEADERS,json={"rows":[bad]}).status_code==422
    r=cli.post("/v1/monitor",headers=HEADERS,json={"rows":rows[:500],"actual":y[:500]})
    assert r.status_code==200,r.text
    assert "auc" in r.json()["quality"]

def test_main_overlay_keeps_authoritative_routes(real,monkeypatch):
    pytest.importorskip("creditdss")
    kind,root,_,_,rows,_=real
    monkeypatch.setenv("ML_REGISTRY",str(root));monkeypatch.setenv("ML_CREDIT_KIND",kind);monkeypatch.setenv("ML_RESEARCH_KEY",KEY)
    from ml.overlay import app
    base=app();paths={getattr(r,"path",None) for r in base.routes}
    assert "/api/health" in paths and "/ml" in paths
    cli=TestClient(base)
    assert cli.get("/ml/").status_code==200
    assert cli.post("/ml/v1/predict",headers=HEADERS,json={"rows":rows[:1]}).status_code==200

def test_raw_ods_inference(real):
    kind,root,_,_,_,_=real
    if kind!="bki":pytest.skip("Raw ODS endpoint only")
    path=os.environ.get("BKI_REAL_SHARD")
    if not path:pytest.skip("Set actual raw shard")
    import pyarrow.parquet as pq
    from ml.bki_data import COLUMNS,EXTRA,aggregate,aggregate_extended
    a,_,_=load_active(root,"credit-bki");extended=any(c.startswith("latest_") for c in a["columns"])
    d=next(pq.ParquetFile(path).iter_batches(batch_size=2000,columns=COLUMNS+(EXTRA if extended else []))).to_pandas()
    d=d[d.id!=d.id.iloc[-1]]
    group=d[d.id==d.id.iloc[0]].copy()
    expected=(aggregate_extended(group,recent=any(c.startswith("recent3_") for c in a["columns"])) if extended else aggregate(group)).fillna(0).reindex(columns=a["columns"],fill_value=0)
    rows=group.drop(columns="id").astype(object).where(group.drop(columns="id").notna(),None).to_dict("records")
    cli=TestClient(create_app(root,kind,KEY))
    r=cli.post("/v1/bki/raw",headers=HEADERS,json={"contracts":rows})
    assert r.status_code==200,r.text
    assert np.isclose(r.json()["source_probability"],a["model"].predict_proba(expected)[0,1])

def test_main_proxy_real_and_unavailable(real):
    pytest.importorskip("creditdss")
    import httpx
    from creditdss.main import create_app as main_app
    from ml.proxy_bridge import mount_proxy
    kind,root,_,_,rows,_=real
    transport=httpx.ASGITransport(app=create_app(root,kind,KEY))
    cli=TestClient(mount_proxy(main_app(),"http://127.0.0.1:8011",transport))
    r=cli.post("/api/ml/v1/predict",headers=HEADERS,json={"rows":rows[:1]})
    assert r.status_code==200,r.text
    def unavailable(req):raise httpx.ConnectError("unavailable")
    cli=TestClient(mount_proxy(main_app(),"http://127.0.0.1:8011",httpx.MockTransport(unavailable)))
    r=cli.post("/api/ml/v1/predict",headers=HEADERS,json={"rows":rows[:1]})
    assert r.status_code==503 and r.json()["authoritative_system_unchanged"]

def test_real_cache_refresh_and_release_gate(real,monkeypatch):
    from ml import runtime
    from ml.release_gate import evaluate
    kind,root,_,_,_,_=real
    original=runtime.load_active;calls=[]
    def counted(*a,**kw):
        calls.append(True);return original(*a,**kw)
    monkeypatch.setattr(runtime,"load_active",counted)
    cli=TestClient(create_app(root,kind,KEY))
    assert cli.get("/health/ready").status_code==200
    assert cli.get("/health/ready").status_code==200
    assert len(calls)==1 and evaluate(root)["production_eligible"] is False
    with (root/"v1"/"model.joblib").open("ab") as f:f.write(b"tamper-test")
    assert cli.get("/health/ready").status_code==503
    assert cli.get("/health/live").status_code==200
    assert "ml_model_ready 0" in cli.get("/metrics",headers=HEADERS).text
