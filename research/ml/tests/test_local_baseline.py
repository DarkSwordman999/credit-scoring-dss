"""Numerical and contract fixtures only. No model quality evidence or real training data."""
import csv
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from ml import local_baseline as m


def key(i):
    return hashlib.sha256(str(i).encode()).hexdigest()


def row(i=1, year=2016):
    r = dict(application_key=key(i), applicant_key=key(i+100_000),
             decision_at=f"{year}-01-01T10:00:00Z", issued_at=f"{year}-01-02T10:00:00Z",
             outcome_observed_through=f"{year+1}-01-02T10:00:00Z",
             label_available_at=f"{year+1}-01-03T10:00:00Z", max_dpd_12m=str(95 if i%2 else 0))
    for f in m.FEATURES:
        r[f] = ("true" if f in m.BOOLEAN else next(iter(m.features.CHOICES[f]))
                if f in m.features.CHOICES else str(1+i%3))
        r[f"{f}_available_at"] = f"{year}-01-01T09:00:00Z"
    return r


def reader(rows):
    s = io.StringIO()
    w = csv.DictWriter(s, fieldnames=m.COLUMNS)
    w.writeheader()
    w.writerows(rows)
    s.seek(0)
    return csv.DictReader(s)


PLAN = {"schema_version":2,"calibration":"platt","bootstrap":m.bootstrap_config(),"windows":{
    k: [f"{yr}-01-01T00:00:00Z",f"{yr}-02-01T00:00:00Z"] for k,yr in
    zip(m.FOLDS,(2016,2019,2022,2025))}}
AS_OF = m.timestamp("2027-01-01T00:00:00Z")


class Contracts(unittest.TestCase):
    def test_strict_columns_and_dates(self):
        r = row()
        r["income_available_at"] = "2016-01-01T11:00:00Z"
        with self.assertRaisesRegex(ValueError,"Future feature"):
            m.prepare_rows(reader([r]),AS_OF,m._plan(PLAN))
        r["income_available_at"] = ""
        with self.assertRaisesRegex(ValueError,"Missing timestamp"):
            m.prepare_rows(reader([r]),AS_OF,m._plan(PLAN))

    def test_exclude_label_that_was_late_and_missing(self):
        late = row(1)
        late["label_available_at"] = "2019-01-02T00:00:00Z"
        missing = row(2)
        missing["income"] = ""
        unknown = row(3)
        unknown["max_dpd_12m"] = ""
        immature = row(4)
        immature["outcome_observed_through"] = "2016-02-01T00:00:00Z"
        parts,c = m.prepare_rows(reader([late,missing,unknown,immature,row(5)]),AS_OF,m._plan(PLAN))
        self.assertEqual(len(parts["train"]),1)
        self.assertEqual(c["missing_label_at_historical_cutoff"],1)
        self.assertEqual(c["missing_by_feature_all_input"]["income"],1)
        self.assertEqual(c["unknown_outcome"],1)
        self.assertEqual(c["immature"],1)
        self.assertEqual(c["eligible"],1)
        self.assertNotIn("application_key",parts["train"].columns)

    def test_applicant_overlap(self):
        a,b = row(1),row(2,2019)
        b["applicant_key"] = a["applicant_key"]
        with self.assertRaisesRegex(ValueError,"Applicant overlap"):
            m.prepare_rows(reader([a,b]),AS_OF,m._plan(PLAN))

    def test_immature_partition_gap_rejected(self):
        plan = json.loads(json.dumps(PLAN))
        plan["windows"]["dev"] = ["2016-03-01T00:00:00Z","2016-04-01T00:00:00Z"]
        with self.assertRaisesRegex(ValueError,"maturity gap"):
            m._plan(plan)

    def test_no_training_on_synthetic_or_missing_permission(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            (path/"plan.json").write_text(json.dumps(PLAN))
            (path/"meta.json").write_text('{"synthetic":true}')
            args = [sys.executable,"-m","ml.local_baseline","--csv",str(path/"nonexistent.csv"),
                    "--metadata",str(path/"meta.json"),"--plan",str(path/"plan.json"),
                    "--expected-plan-sha256",m.sha(path/"plan.json"),"--output",str(path/"out")]
            denied = subprocess.run(args,cwd=m.ROOT/"research", capture_output=True,text=True)
            self.assertEqual(denied.returncode,2)
            self.assertIn("permission confirmation",denied.stderr)
            denied = subprocess.run(args+["--confirm-authorized-real-data"],cwd=m.ROOT/"research",capture_output=True,text=True)
            self.assertEqual(denied.returncode,2)
            self.assertIn("Real, authorised",denied.stderr)
            self.assertFalse((path/"out").exists())

    def test_extra_personal_column_is_refused(self):
        raw = reader([row()])
        raw.fieldnames = [*raw.fieldnames,"passport"]
        with self.assertRaisesRegex(ValueError,"Exact pseudonymized"):
            m.prepare_rows(raw,AS_OF,m._plan(PLAN))


class NumericalFixtures(unittest.TestCase):
    def fixture(self):
        records=[]
        for j,yr in enumerate((2016,2019,2022,2025)):
            for i in range(240):
                r=row(i+1+1000*j,yr)
                # Controlled fixture with mixed classes, not claims about real credit risk.
                r["age"]=str(25+i%30)
                r["income"]=str(20000+4000*(i%13))
                r["amount"]=str(10000+200*(i%11))
                r["pdn"]=str((i%13)/10)
                r["max_dpd"]=str(i%5)
                r["current_dpd"]=str(i%3)
                records.append(r)
        return m.prepare_rows(reader(records),AS_OF,m._plan(PLAN))[0]

    def test_baselines_and_calibration_aggregate_only(self):
        parts=self.fixture()
        result=m.evaluate_parts(parts,"platt")
        self.assertEqual(set(result),{"expert_card","logreg_same_14","logreg_all_40_research","stop_factor_count"})
        for value in result.values():
            self.assertEqual(value["raw"]["n"],240)
            self.assertIsNotNone(value["raw"]["auc"])
        self.assertIsNone(result["stop_factor_count"]["raw"]["brier"])
        self.assertIsNone(result["stop_factor_count"]["raw"]["curve"])
        self.assertIsNone(result["stop_factor_count"]["raw_risk_class_diagnostics"])
        self.assertIn(result["logreg_same_14"]["selection"]["selected_c"],m.C_VALUES)
        self.assertIn("suppressed",result["expert_card"]["raw_segments"]["channel"]["online"]["status"])
        # JSON must contain no NaN/infinity and no individual rows.
        json.dumps(result,allow_nan=False)

    def test_test_labels_do_not_select_or_refit(self):
        parts=self.fixture()
        original=parts["test"].copy(deep=True)
        a=m.evaluate_parts(parts,"isotonic")
        pd.testing.assert_frame_equal(original,parts["test"])
        parts["test"]["target"]=1-parts["test"]["target"]
        b=m.evaluate_parts(parts,"isotonic")
        for model in a:
            self.assertEqual(a[model]["selection"],b[model]["selection"])
            self.assertEqual(a[model]["calibration"],b[model]["calibration"])
            self.assertEqual(a[model]["raw"]["mean_pd"],b[model]["raw"]["mean_pd"])
            self.assertEqual(a[model]["stress"]["raw"]["mean_absolute_change_in_prediction_or_count"],
                             b[model]["stress"]["raw"]["mean_absolute_change_in_prediction_or_count"])
            self.assertEqual(a[model]["stress"]["missing_input"]["coverage"],.9)

    def test_isotonic_calibrates_rank_without_touching_holdout(self):
        transform,info=m._calibrator(np.array([0,0,1,1]),np.array([0,1,1,1]),"isotonic",False)
        self.assertEqual(info["status"],"fitted")
        np.testing.assert_allclose(transform([0,1]),[.5,1.])

    def test_no_calibration_without_independent_cohort(self):
        transform,info=m._calibrator([0,0],[0,1],"platt",False)
        self.assertIsNone(transform)
        self.assertIn("uncalibrated",info["status"])
        with self.assertRaisesRegex(ValueError,"Insufficient"): m.evaluate_parts({"train":pd.DataFrame({"target":[0,1]})},"platt")

    def test_risk_grade_support_and_ratio(self):
        y=[1]*30+[0]*90+[1]*20+[0]*20
        p=[.3]*120+[.03]*40
        result=m._risk_class_diagnostics(y,p)
        self.assertAlmostEqual(result["classes"]["E"]["predicted_observed_ratio"],1.2)
        self.assertTrue(result["classes"]["E"]["ratio_within_exploratory_band"])
        self.assertEqual(result["classes"]["B"],{"status":"suppressed_insufficient_sample"})
        self.assertEqual(len(result["cutoff_diagnostics"]),4)

    def test_one_class_undefined_ranking(self):
        out=m._rank_report([True,True],[.2,.3],True)
        self.assertIsNone(out["auc"])
        self.assertIsNone(out["gini"])
        self.assertIsNone(out["ks"])
        self.assertIsNone(out["calibration_fit"]["slope"])


if __name__=="__main__":
    unittest.main()
