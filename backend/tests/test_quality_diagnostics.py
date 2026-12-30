"""Numerical invariants on test fixtures, not ML quality claims."""
import pytest

from creditdss.scoring import metrics


def test_reliability_curve_keeps_ties_and_counts():
    pds = [.1]*11 + [.2]*3 + [.9]*2
    labels = [False]*10 + [True, False, True, False, True, True]
    rows = metrics.calibration_curve(pds, labels, bins=10)
    assert sum(r["n"] for r in rows) == len(pds)
    assert sum(r["bad"] for r in rows) == sum(labels)
    assert all(a["pd_max"] < b["pd_min"] for a, b in zip(rows, rows[1:]))
    assert rows[0]["n"] == 11


def test_known_calibration_slope():
    # Exactly calibrated grouped rates: an analytic numerical fixture.
    pds = [.1]*100 + [.2]*100 + [.5]*100 + [.8]*100
    labels = [True]*10 + [False]*90 + [True]*20 + [False]*80 + [True]*50 + [False]*50 + [True]*80 + [False]*20
    fit = metrics.calibration_slope(pds, labels)
    assert fit["status"] == "evaluated"
    assert fit["slope"] == pytest.approx(1, abs=1e-6)
    assert fit["intercept"] == pytest.approx(0, abs=1e-6)


def test_calibration_slope_unavailable_when_separated_or_constant():
    for pds, labels in [([.2]*20, [False, True]*10), ([.1]*20+[.9]*20,[False]*20+[True]*20), ([.2]*20,[True]*20), ([], [])]:
        assert metrics.calibration_slope(pds, labels)["slope"] is None


def test_cutoff_counts_and_undefined_denominators():
    result = metrics.threshold_metrics([.1,.2,.3,.4], [False, True, False, True], .3)
    assert [result[k] for k in ("tp","fp","fn","tn")] == [1,1,1,1]
    assert result["precision"] == result["recall"] == .5
    assert metrics.threshold_metrics([.1], [False], .3)["precision"] is None


@pytest.mark.parametrize("value,status", [(None,"insufficient_data"),(.09,"normal"),(.1,"warning"),(.25,"warning"),(.2501,"action")])
def test_psi_bands(value,status):
    assert metrics.psi_level(value) == status
