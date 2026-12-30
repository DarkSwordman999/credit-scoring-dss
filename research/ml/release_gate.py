"""Explicit release readiness assessment for research models. Never promotes or deploys."""
import argparse
import json
from datetime import datetime, timezone, timedelta
from pathlib import Path
from .lifecycle import inspect, state, load_json, valid_version, sha256
from .parity_contract import number, valid_parity, rights_verified

AUDIT_MAX_AGE = timedelta(days=7)
LOCK_ROOT = Path(__file__).resolve().parents[1]


def _audit_blockers(path, portable, now):
    if path is None:
        return ["fresh dependency vulnerability audit required"]
    blockers=[]
    try:
        audit=json.loads(Path(path).read_text(encoding="utf-8"))
        if "dependencies" in audit:
            findings=[f"{d['name']}:{v['id']}" for d in audit["dependencies"] for v in d.get("vulns",[])]
            blockers.append("raw audit must be bound to the exact runtime lock and approved time")
        else:
            if not isinstance(audit["vulnerabilities"],list):
                raise ValueError("Malformed findings")
            findings=[f"{v['package']}:{v['id']}" for v in audit["vulnerabilities"]]
            lock=LOCK_ROOT/("requirements-portable-linux.lock" if portable else "requirements-service-linux.lock")
            if not lock.exists() or audit.get("lock_sha256")!=sha256(lock):
                blockers.append("audit report does not match current runtime lock")
            stamp=datetime.fromisoformat(audit["checked_utc"].replace("Z","+00:00"))
            if stamp.tzinfo is None or stamp>now or now-stamp>AUDIT_MAX_AGE:
                blockers.append("fresh dependency vulnerability audit required (age at most 7 days)")
        if findings:
            blockers.append("unresolved dependency advisories: "+", ".join(findings))
    except (OSError,ValueError,KeyError,TypeError,AttributeError,OverflowError):
        blockers.append("dependency audit unavailable or invalid")
    return blockers


def evaluate(root,version=None,audit_report=None,*,now=None):
    try:
        v=version or state(root).get("active")
        if not v:
            return {"research_usable":False,"production_eligible":False,"blockers":["no active model"]}
        header=load_json(Path(root)/valid_version(v)/"manifest.json")
        portable=header.get("format")=="onnx-research-v1"
        if portable:
            from .portable import inspect_portable
            m=inspect_portable(root,v)
        else:
            m=inspect(root,v)
        domain=m["domain"]
        metrics=m["metrics"]
        limits=m.get("limitations",[])
        if (m.get("production_eligible") is not False or not isinstance(domain,str)
                or not isinstance(metrics,dict) or any(v is not None and not number(v) for v in metrics.values())
                or not isinstance(limits,list) or any(not isinstance(x,str) for x in limits)):
            raise ValueError("Malformed research manifest")
        if domain.startswith("credit-") and metrics.get("auc") is not None and not number(metrics["auc"],0,1):
            raise ValueError("Invalid AUC")
    except Exception:
        return {"research_usable":False,"production_eligible":False,"blockers":["artifact verification failed"]}

    blockers=list(limits)
    research_blockers=[]
    if not rights_verified(m):
        research_blockers.append("written research/derived-model permission not verified")
    if portable:
        if not valid_parity(m.get("parity")):
            research_blockers.append("frozen holdout ONNX parity evidence missing, incomplete or outside tolerance")
        # A hash is integrity, not executability. Do not parse a model whose
        # research-use rights have not been independently attested.
        if not research_blockers:
            try:
                from .portable import load_version
                load_version(root,v,domain)
            except Exception:
                research_blockers.append("portable graph cannot be loaded in the exact runtime")
    else:
        # Never deserialize legacy joblib in a release gate as a verification probe.
        research_blockers.append("legacy model execution not verified by integrity-only gate")
    if domain.startswith("credit-"):
        auc=metrics.get("auc")
        if auc is None or auc<.75:
            blockers.append("AUC < required 0.75 or not evaluated")
        blockers += ["local 90+ DPD/12-month target validation missing",
                     "real funded/rejected data and legally reviewed fairness/decision controls missing"]
    elif domain=="flower-tokyo":
        blockers += ["local retail SKU/store demand and closure/stockout records missing",
                     "actual batch, cost, spoilage and procurement policy validation missing"]
    else:
        research_blockers.append("unrecognized business domain")
    research_blockers += _audit_blockers(audit_report,portable,now or datetime.now(timezone.utc))
    blockers += research_blockers
    blockers.append("operator-approved production release and real environment acceptance not available")
    # Research registry is intentionally structurally prohibited from production promotion.
    return {"version":v,"domain":domain,"metrics":metrics,"research_usable":not research_blockers,
            "production_eligible":False,"blockers":list(dict.fromkeys(blockers))}


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root",type=Path,required=True)
    p.add_argument("--version")
    p.add_argument("--audit-report",type=Path)
    a=p.parse_args()
    r=evaluate(a.root,a.version,a.audit_report)
    print(json.dumps(r,ensure_ascii=False,indent=2,allow_nan=False))
    raise SystemExit(0 if r["production_eligible"] else 2)


if __name__=="__main__":
    main()
