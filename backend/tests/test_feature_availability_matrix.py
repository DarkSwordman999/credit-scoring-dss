"""The point-in-time review must cover every current operational feature."""
from pathlib import Path
import re

from creditdss.scoring.features import LABELS


def test_availability_matrix_covers_exact_operational_feature_schema():
    source = Path(__file__).resolve().parents[2] / "docs" / "FEATURE_AVAILABILITY_MATRIX.md"
    content = source.read_text(encoding="utf-8")
    keys = re.findall(r"^\| `([a-z0-9_]+)` \|", content, re.MULTILINE)
    assert len(keys) == len(set(keys)) == len(LABELS)
    assert set(keys) == set(LABELS)
