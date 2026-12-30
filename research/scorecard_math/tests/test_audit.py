"""Deterministic contract tests, not validation data."""
import math
import unittest
from research.scorecard_math.audit import audit


def test_default_card_math():
    report = audit()
    result = report["scorecard"]
    assert result["characteristics"] == 14
    assert result["algebraic_score_bounds"] == [295.0, 719.0]
    assert all(result["pd_properties"].values())
    assert result["bin_failures"] == 0
    assert result["boundary_checks"] > 0
    assert result["reconstruction_failures"] == 0
    assert len(result["intended_monotonic_pass"]) == 8
    assert not result["intended_monotonic_fail"]
    assert set(result["numeric_not_assumed_monotonic"]) == {
        "age", "history_months", "active_loans"
    }
    assert math.isclose(result["pdo_log_odds_coefficient"], math.log(2)/20)


def test_matrix_invariants():
    result = audit()["matrix"]
    assert result["cells"] == 15
    assert result["selection_checks"] == 45
    assert result["class_boundary_checks"] == 8
    assert result["adjacent_comparisons"] == 22
    assert result["outside_matrix_has_no_rule"]
    assert all(v == 0 for k,v in result.items() if k.endswith("failures"))


def test_audit_does_not_claim_empirical_quality():
    report = audit()
    assert report["empirical_metrics"] is None
    assert report["expected_loss"]["lgd_ead_empirical_validation"] is None
    assert report["kind"] == "mathematical_audit_not_empirical_validation"
    assert len(report["source_sha256"]) == 64
    assert report == audit()


def test_existing_validator_findings_recorded():
    result = audit()["scorecard"]
    # Document current behavior without silently changing the policy.
    assert "nonfinite_base_odds" in result["accepted_invalid_configurations"]
    assert "duplicate_characteristic" in result["accepted_invalid_configurations"]
    assert result["direct_function_invalid_input_behavior"]["score_nan"] == "nonfinite"


def load_tests(loader, tests, pattern):
    return unittest.TestSuite(unittest.FunctionTestCase(fn) for fn in (
        test_default_card_math, test_matrix_invariants,
        test_audit_does_not_claim_empirical_quality, test_existing_validator_findings_recorded,
    ))
