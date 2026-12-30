"""Small, data-free ONNX parity/provenance checks; no trainer or graph imports."""
import math
import re

HEX = re.compile(r"[a-f0-9]{64}\Z")
PROB_TOL = 2e-5
AUC_TOL = 1e-4


def digest_string(value):
    return isinstance(value,str) and HEX.fullmatch(value) is not None


def number(value,lo=None,hi=None):
    if type(value) not in (int,float):
        return False
    try:
        return math.isfinite(value) and (lo is None or value>=lo) and (hi is None or value<=hi)
    except OverflowError:
        return False


def rights_verified(metadata):
    """Owner attestation, not a legal verification or a distribution license."""
    return (metadata.get("research_use_authorized") is True
            and isinstance(metadata.get("rights_reference"),str)
            and bool(metadata["rights_reference"].strip())
            and isinstance(metadata.get("rights_verified_by"),str)
            and bool(metadata["rights_verified_by"].strip()))


def valid_parity(report):
    """Numerical evidence with explicit frozen holdout and input-boundary coverage.

    Historical parity reports can remain valid descriptions of earlier runs, but
    do not satisfy the stronger evidence contract without actual new verification.
    """
    if not isinstance(report,dict):
        return False
    original,exported=report.get("original_metrics"),report.get("onnx_metrics")
    return (type(report.get("n")) is int and report["n"]>=2
            and digest_string(report.get("holdout_sha256"))
            and number(report.get("max_abs_probability"),0,PROB_TOL)
            and number(report.get("mean_abs_probability"),0,report["max_abs_probability"])
            and isinstance(original,dict) and isinstance(exported,dict)
            and number(original.get("auc"),0,1) and number(exported.get("auc"),0,1)
            and abs(original["auc"]-exported["auc"])<=AUC_TOL
            and report.get("complete_frozen_holdout_verified") is True)


def validate_export_plan(plan):
    """Fixed historical ID range is conversion parity, not a new business test."""
    if (not isinstance(plan,dict) or plan.get("schema_version")!=1
            or not rights_verified(plan) or plan.get("trusted_local_artifacts_verified") is not True
            or plan.get("complete_frozen_holdout_verified") is not True
            or any(not digest_string(plan.get(k)) for k in
                ("parquet_sha256","active_model_sha256","fallback_model_sha256"))):
        raise ValueError("Written authorization and frozen source/model evidence required")
    c=plan.get("cohort")
    if (not isinstance(c,dict) or set(c)!={"start","end","step","remainder","expected_n"}
            or any(type(c[k]) is not int for k in c)
            or c["start"]!=2550000 or c["end"]!=3000000 or not 1<=c["step"]<=100
            or not 0<=c["remainder"]<c["step"]):
        raise ValueError("Invalid predetermined parity cohort")
    first=c["start"]+(c["remainder"]-c["start"])%c["step"]
    if c["expected_n"]!=len(range(first,c["end"],c["step"])):
        raise ValueError("Incomplete predetermined parity cohort")
    return c


def expected_parity_ids(cohort,ids,labels):
    """No duplicate, unexpected, missing or training IDs, both valid label classes."""
    import numpy as np
    ids=np.asarray(ids)
    y=np.asarray(labels)
    c=cohort
    expected=np.arange(c["start"]+(c["remainder"]-c["start"])%c["step"],c["end"],c["step"])
    if (ids.ndim!=1 or ids.dtype.kind not in "iu" or y.shape!=ids.shape
            or not np.array_equal(np.sort(ids),expected)
            or not np.isin(y,[0,1]).all() or len(np.unique(y))!=2):
        raise ValueError("Parity cohort incomplete or outside predeclared IDs")
