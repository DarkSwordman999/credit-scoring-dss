"""Evaluate paired expert-scorecard/ML predictions on verified matured local outcomes.
All supplied probabilities must be frozen before outcome; no training or decisions here.
"""
import argparse
import json
from pathlib import Path
import numpy as np
import pandas as pd
from ml.local_data import validate
from ml.quality import scores


def compare(outcomes: Path, meta_file: Path, predictions: Path, expert_version: str, ml_version: str) -> dict:
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    actual, _ = validate(pd.read_csv(outcomes, dtype={"application_key": "string"}), meta)
    d = pd.read_csv(predictions, dtype={"application_key": "string"})
    fields = {"application_key", "expert_pd", "ml_pd", "expert_at", "ml_at"}
    if set(d.columns) != fields or d.empty or d.application_key.isna().any() or d.application_key.duplicated().any():
        raise ValueError("Exact pseudonymous paired prediction contract required")
    if not expert_version.strip() or not ml_version.strip():
        raise ValueError("Frozen model versions required")
    if set(d.application_key) != set(actual.application_key):
        raise ValueError("Predictions must cover exactly the matured outcome cohort; no cherry-picking")
    pair = actual[["application_key", "issued_at", "default90_12m"]].merge(d, on="application_key", validate="one_to_one")
    for field in ("expert_at", "ml_at"):
        date = pd.to_datetime(pair[field], errors="raise").dt.normalize()
        if date.isna().any() or (date > pair.issued_at).any():
            raise ValueError("Both predictions must have existed by issuance; no outcome leakage")
    for field in ("expert_pd", "ml_pd"):
        p = pd.to_numeric(pair[field], errors="raise")
        if not np.isfinite(p).all() or not p.between(0, 1).all():
            raise ValueError("Invalid probability")
        pair[field] = p
    y = pair.default90_12m.to_numpy()
    if len(y) < 100 or len(np.unique(y)) != 2:
        raise ValueError("Insufficient independent labelled observations")
    return {"target": meta["target_definition"], "n": len(y), "events": int(y.sum()),
            "expert": {"version": expert_version, **scores(y, pair.expert_pd.to_numpy())},
            "ml": {"version": ml_version, **scores(y, pair.ml_pd.to_numpy())},
            "note": "Paired observed matured cohort; operator must verify source and frozen predictions. Research evaluation only; no automatic model approval."}


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("outcomes", "metadata", "predictions", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--expert-version", required=True)
    p.add_argument("--ml-version", required=True)
    a = p.parse_args()
    result = compare(a.outcomes, a.metadata, a.predictions, a.expert_version, a.ml_version)
    a.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
