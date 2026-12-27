"""Small deterministic fixture for label boundaries; never used for training."""
import pandas as pd
from ml.abs_auto_benchmark import cohort


def test_observed_default_requires_full_coverage_and_no_conflicts():
    records = []
    for asset in ["1", "2", "3", "4", "5"]:
        for age in range(1, 13):
            if asset == "3" and age == 8:
                continue
            row = {
                "assetNumber": asset, "originationDate": "2023-01-01",
                "originalFirstPaymentDate": "2023-02-01",
                "reportingPeriodEndingDate": pd.Timestamp("2023-01-31") + pd.offsets.MonthEnd(age),
                "currentDelinquencyStatus": 90 if asset == "1" and age == 12 else 0,
                "originalLoanAmount": 18000, "originalLoanTerm": 60,
                "obligorCreditScore": 620, "paymentToIncomePercentage": 0.1,
                "obligorIncomeVerificationLevelCode": "1",
                "obligorEmploymentVerificationCode": "1", "coObligorIndicator": False,
            }
            records.append(row)
            if asset == "4" and age == 7:
                records.append({**row, "currentDelinquencyStatus": 90})
            if asset == "5" and age == 5:
                records[-1]["currentDelinquencyStatus"] = None
    samples, stats = cohort(pd.DataFrame(records))
    assert samples.label.to_dict() == {"1": 1, "2": 0}
    assert stats["usable"] == 2 and stats["events"] == 1
