"""Offline tamper-evident snapshot verification. No DB connection or record content output."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import sys


def unique_object(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("Duplicate JSON key")
        out[key] = value
    return out


def reject_constant(_):
    raise ValueError("Non-finite JSON value")


def canonical(record):
    return json.dumps(record, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def checkpoint(path, *, prefix=False, through_id=None):
    head = hashlib.sha256(b"creditdss-audit-snapshot-v1").digest()
    count = 0
    first = last = previous = None
    with path.open(encoding="utf-8") as src:
        for line in src:
            row = json.loads(line, object_pairs_hook=unique_object, parse_constant=reject_constant)
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0:
                raise ValueError("Positive integer audit ID required")
            if previous is not None and row["id"] <= previous:
                raise ValueError("Audit IDs must be strictly increasing")
            previous = row["id"]
            # Verify only the anchored prefix; validate ordering of subsequent rows,
            # but make no claim about their content until separately anchored.
            if prefix and (through_id is None or row["id"] > through_id):
                continue
            if first is None:
                first = row["id"]
            last = row["id"]
            count += 1
            head = hashlib.sha256(b"\x01"+head+hashlib.sha256(canonical(row)).digest()).digest()
    return {"schema": "creditdss-audit-snapshot-v1", "count": count,
            "first_id": first, "last_id": last, "head_sha256": head.hex()}


def seal(snapshot, anchor):
    # Exclusive create, no overwrite. The anchor must be kept independently by an authorized custodian.
    evidence = checkpoint(snapshot)
    fd = os.open(anchor, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(evidence, f, sort_keys=True, indent=2)
        f.write("\n")
    return evidence


def verify(snapshot, anchor):
    expected = json.loads(anchor.read_text(encoding="utf-8"), object_pairs_hook=unique_object,
                          parse_constant=reject_constant)
    if not isinstance(expected, dict) or expected.get("schema") != "creditdss-audit-snapshot-v1":
        raise ValueError("Unrecognized checkpoint schema")
    last_id = expected.get("last_id")
    if last_id is not None and (type(last_id) is not int or last_id <= 0):
        raise ValueError("Invalid checkpoint boundary")
    if checkpoint(snapshot, prefix=True, through_id=last_id) != expected:
        raise ValueError("Snapshot does not match external checkpoint")
    return expected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["seal", "verify"])
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("anchor", type=Path)
    a = parser.parse_args()
    try:
        result = (seal if a.action == "seal" else verify)(a.snapshot, a.anchor)
    except (OSError, ValueError):
        print("Audit snapshot verification failed (no record content emitted)", file=sys.stderr)
        raise SystemExit(1)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
