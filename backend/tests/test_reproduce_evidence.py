"""Regression: Git line endings do not alter canonical evidence hashes."""
import hashlib
import importlib.util
from pathlib import Path

import pytest

tool_path = Path(__file__).resolve().parents[2] / "tools/reproduce.py"
spec = importlib.util.spec_from_file_location("reproduce_tool", tool_path)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)


def test_report_canonical_lf_only(tmp_path):
    p = tmp_path / "report.json"
    baseline = b'{"n": 42}\n'
    expected = hashlib.sha256(baseline).hexdigest()
    p.write_bytes(baseline.replace(b"\n", b"\r\n"))
    tool.require_report_hash(p, expected)
    with pytest.raises(ValueError):
        tool.require_hash(p, expected)  # raw source/weights stay byte-exact
    p.write_bytes(b'{"n": 43}\r\n')
    with pytest.raises(ValueError):
        tool.require_report_hash(p, expected)
