"""One local research pipeline: verified source -> features -> ordered tuning -> candidate registry.
Use with a scheduler only for operator-approved data snapshots. Never promotes automatically.
"""
import argparse,json
from pathlib import Path
import pandas as pd
from .lifecycle import sha256,load_json,valid_version
from .bondora_data import extract,read
from .bki_data import build,extract_archive
from .tune import run

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--kind",choices=["bondora","bki"],required=True)
    for x in ("source","work","registry"):p.add_argument("--"+x,type=Path,required=True)
    p.add_argument("--expected-sha256",required=True);p.add_argument("--version",default="auto")
    p.add_argument("--remainder",type=int,choices=[1,3],default=1);p.add_argument("--if-changed",action="store_true")
    a=p.parse_args()
    digest=sha256(a.source)
    if a.version=="auto":a.version=f"{a.kind}-r{a.remainder}-{digest[:16]}"
    valid_version(a.version)
    if digest!=a.expected_sha256.lower():raise ValueError("Source digest mismatch")
    if a.if_changed:
        for path in a.registry.glob("*/manifest.json"):
            m=load_json(path);conf=m.get("pipeline_config",{})
            remainder=conf.get("remainder")
            # Existing first-stage manifests predate the explicit pipeline_config field.
            if remainder is None and m.get("domain")=="credit-bondora":remainder=1
            if remainder is None and m.get("domain")=="credit-bki" and len(m.get("schema",[]))==99:remainder=1
            if m.get("domain")=="credit-"+a.kind and m.get("data_sha256")==digest and remainder==a.remainder:
                print("Unchanged source and configuration; candidate already exists",m["version"]);return
    if (a.registry/a.version).exists():raise FileExistsError("Immutable registry version already exists")
    a.work.mkdir(parents=True,exist_ok=False)
    if a.kind=="bondora":
        path=a.work/"origin.csv";extract(a.source,path);d=read(path)
    else:
        directory=a.work/"ods";extract_archive(a.source,directory)
        d,meta=build(directory,20,a.remainder,extended=(a.remainder==3))
        d.to_parquet(a.work/"features.parquet")
        (a.work/"dataset.json").write_text(json.dumps(meta,indent=2),encoding="utf-8")
    run(d,a.kind,a.work/"candidate",digest,a.registry,a.version,a.remainder)
    print("Candidate registered; review metrics before explicit research promotion. No production change.")
if __name__=="__main__":main()
