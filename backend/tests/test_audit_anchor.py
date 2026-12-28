"""Test offline anchor on disposable, non-personal fixtures."""
import importlib.util
import json
from pathlib import Path
import pytest


spec = importlib.util.spec_from_file_location("audit_anchor", Path(__file__).parents[2] / "tools/audit_anchor.py")
audit_anchor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit_anchor)


def test_anchor_detects_modification_deletion_insertion_and_reordering(tmp_path):
    data = tmp_path / "snapshot.jsonl"
    anchor = tmp_path / "anchor.json"
    rows = [{"id": 1, "action": "a"}, {"id": 3, "action": "b"}]
    def write(items):
        data.write_text("".join(json.dumps(row)+"\n" for row in items))
    write(rows)
    original = audit_anchor.seal(data, anchor)
    assert original["count"] == 2 and audit_anchor.verify(data, anchor) == original
    write(rows + [{"id": 4, "action": "unanchored append"}])
    assert audit_anchor.verify(data, anchor) == original
    with pytest.raises(FileExistsError):
        audit_anchor.seal(data, anchor)
    for altered in ([{"id": 1, "action":"x"}, rows[1]], rows[1:], [rows[0], {"id":2}, rows[1]], rows[::-1]):
        write(altered)
        with pytest.raises(ValueError):
            audit_anchor.verify(data, anchor)


def test_anchor_rejects_duplicate_keys_and_invalid_ids(tmp_path):
    data = tmp_path / "snapshot.jsonl"
    for text in ('{"id":1,"id":2}\n', '{"id":true}\n', '{"id":-1}\n', '{"id":1,"v":NaN}\n'):
        data.write_text(text)
        with pytest.raises(ValueError):
            audit_anchor.checkpoint(data)
