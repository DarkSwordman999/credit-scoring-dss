"""Verify tracked experiment evidence, or replay with explicitly supplied, hash-verified inputs."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
RESEARCH = ROOT / "research"
MANIFEST = RESEARCH / "docs/evidence-manifest.json"


def digest(path: Path) -> str:
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def require_hash(path, expected):
    if digest(path) != expected:
        raise ValueError(f"SHA256 mismatch: {path.name}")


def require_report_hash(path: Path, expected: str) -> None:
    # Git on Windows may check out tracked text as CRLF. Normalize only
    # these committed JSON report bytes, never input datasets or weights.
    raw = path.read_bytes()
    if hashlib.sha256(raw.replace(b"\r\n", b"\n")).hexdigest() != expected:
        raise ValueError(f"SHA256 mismatch: {path.name}")


def evidence():
    manifest = json.loads(MANIFEST.read_text())
    for name, sha in manifest["reports"].items():
        require_report_hash(ROOT / name, sha)
    def read(name):
        return json.loads((RESEARCH / "docs/results" / name).read_text())
    b = read("bondora_benchmark.json")
    s = read("bki-sequence-benchmark.json")
    o = read("bki-sequence-blend-onnx-v2.json")
    gate = read("portable_large_release_gate.json")
    if s["source_sha256"] != manifest["source_sha256"]["ods_archive"]:
        raise ValueError("ODS source provenance mismatch")
    if gate["production_eligible"] or s["test"] != o["n"]:
        raise ValueError("Unexpected evidence: review the release gate and cohorts")
    print("OFFLINE: tracked report SHA256 verified; datasets/models not re-trained.")
    print("Bondora test:", b["cohorts"]["test"]["n"],
          "MLP AUC:", b["models"]["mlp_adam"]["test_calibrated"]["auc"],
          "WoE Brier:", b["models"]["woe_logreg"]["test_calibrated"]["brier"])
    print("ODS test:", s["test"], "selected:", s["selected"],
          "AUC:", s["test_results"][s["selected"]]["auc"],
          "Brier:", s["test_results"][s["selected"]]["brier"])
    print("ONNX max absolute probability difference:", o["max_abs_probability"])
    print("Research release gate: production_eligible=false")
    return manifest, b, s


def compare(actual, expected, models, *, key=None):
    """Compare same cohorts; fail rather than silently bless a material difference."""
    for name in models:
        a, e = actual[name], expected[name]
        if key:
            a, e = a[key], e[key]
        for metric in ("auc", "pr_auc", "brier", "log_loss"):
            delta = abs(a[metric] - e[metric])
            print(f"{name} {metric}: {a[metric]:.6f} (reference {e[metric]:.6f})")
            if not math.isfinite(delta) or delta > .002:
                raise ValueError(f"Metric differs beyond stated tolerance: {name}/{metric}")


def run_module(name, *args):
    env = {**os.environ, "PYTHONHASHSEED":"42", "OMP_NUM_THREADS":"2",
           "OPENBLAS_NUM_THREADS":"2", "MKL_NUM_THREADS":"2"}
    subprocess.run([sys.executable, "-m", name, *map(str, args)], cwd=RESEARCH,
                   env=env, check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--bondora-xlsx", type=Path)
    source.add_argument("--ods-archive", type=Path)
    parser.add_argument("--ods-prior", type=Path, help="Trusted stage-6 local joblib only; SHA256 required")
    parser.add_argument("--confirm-authorized-ods", action="store_true", help="Written organizer authorization obtained; no public redistribution implied")
    parser.add_argument("--output", type=Path, help="New private output directory (must not exist)")
    parser.add_argument("--contracts", action="store_true", help="Run golden/property tests with backend test dependencies")
    args = parser.parse_args()
    if args.ods_archive and not args.confirm_authorized_ods:
        parser.error("ODS replay requires confirmed written organizer authorization; see research/docs/ML_ODS_TARGET_PROVENANCE.md")
    manifest, bondora, ods = evidence()
    if args.contracts:
        subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_model_contract.py"], cwd=ROOT/"backend", check=True)
    if not (args.bondora_xlsx or args.ods_archive):
        if args.output or args.ods_prior:
            parser.error("output/prior require a source")
        return
    if not args.output:
        parser.error("Explicit source replay requires --output")
    hashes = manifest["source_sha256"]
    out = args.output.resolve()
    # Do not place individual data or model artifacts in the Git worktree.
    if out == ROOT or ROOT in out.parents:
        parser.error("Use a private output directory outside this repository")
    if args.bondora_xlsx:
        src = args.bondora_xlsx.resolve()
        require_hash(src, hashes["bondora_xlsx"])
        if args.ods_prior:
            parser.error("--ods-prior is only valid for ODS")
    else:
        if not args.ods_prior:
            parser.error("ODS sequence reproduction additionally requires the original trusted stage-6 model")
        src, prior = args.ods_archive.resolve(), args.ods_prior.resolve()
        require_hash(src, hashes["ods_archive"])
        require_hash(prior, hashes["ods_sequence_prior"])
    out.mkdir(mode=0o700, parents=False, exist_ok=False)
    if args.bondora_xlsx:
        csv = out / "bondora-origin.csv"
        run_module("ml.bondora_data", "--xlsx", src, "--csv", csv)
        run_module("ml.real_benchmark", "--csv", csv, "--output", out/"benchmark")
        actual = json.loads((out/"benchmark/benchmark.json").read_text())
        if actual["cohorts"] != bondora["cohorts"]:
            raise ValueError("Cohort mismatch")
        compare(actual["models"], bondora["models"], bondora["models"], key="test_calibrated")
    else:
        parquet = out/"bki-sequence.parquet"
        run_module("ml.bki_data", "--archive", src, "--work-dir", out/"ods",
                   "--output", parquet, "--step", 10, "--remainder", 4,
                   "--extended", "--recent", "--sequence", "--spool", out/"sequence-shards")
        run_module("ml.sequence_bki", "--parquet", parquet, "--source", src,
                   "--prior", prior, "--output", out/"benchmark")
        actual = json.loads((out/"benchmark/metrics.json").read_text())
        if any(actual[k] != ods[k] for k in ("train", "calibration", "test", "events", "features", "selected")):
            raise ValueError("Cohort or selection mismatch")
        compare(actual["test_results"], ods["test_results"], ods["test_results"])
    print("Replay completed on supplied source; numerical comparison within ±0.002.")
    print("No bank production validation is implied.")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Verification/replay failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
