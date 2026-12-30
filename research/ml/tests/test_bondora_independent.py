"""Contract, optimizer and stage-order fixtures; never train a model on synthetic data."""
import csv
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

from ml import bondora_independent as m


AS_OF=m.stamp("2027-01-01T00:00:00Z")
YEARS=(2017,2019,2021,2023,2025)
PLAN={"schema_version":1,"protocol":m.fixed_protocol(),"windows":{
    k:[f"{y}-11-05T00:00:00Z",f"{y}-11-09T00:00:00Z"] for k,y in zip(m.FOLDS,YEARS)}}


def key(i):
    return hashlib.sha256(str(i).encode()).hexdigest()


def row(i=1,y=2017):
    return {"application_key":key(i),"applicant_key":key(i+10000),"related_group_key":key(i+20000),
            "loan_issued_at":f"{y}-11-06T00:00:00Z",
            "outcome_observed_through":f"{y+1}-11-06T00:00:00Z",
            "label_available_at":f"{y+1}-11-07T00:00:00Z",m.TARGET:"1",
            "issued_amount":"100","initial_loan_duration":"12","combined_income":"20","country":"EE",
            **{f"{n}_available_at":f"{y}-11-05T12:00:00Z" for n in m.FEATURES}}


def reader(rows):
    f=io.StringIO()
    w=csv.DictWriter(f,fieldnames=m.COLUMNS)
    w.writeheader();w.writerows(rows);f.seek(0)
    return csv.DictReader(f)


class Protocol(unittest.TestCase):
    def test_explicit_maturity_gap_and_fresh_final(self):
        self.assertEqual(len(m.validate_plan(PLAN,AS_OF)),5)
        p=json.loads(json.dumps(PLAN))
        p["windows"]["weight"]=["2018-01-01T00:00:00Z","2018-02-01T00:00:00Z"]
        with self.assertRaisesRegex(ValueError,"maturity gap"):
            m.validate_plan(p,AS_OF)
        p=json.loads(json.dumps(PLAN))
        p["windows"]["final"]=["2025-07-01T00:00:00Z","2025-08-01T00:00:00Z"]
        with self.assertRaisesRegex(ValueError,"Historical holdout"):
            m.validate_plan(p,AS_OF)
        with self.assertRaisesRegex(ValueError,"Whole final window"):
            m.validate_plan(PLAN,m.stamp("2026-11-06T00:00:00Z"))

    def test_historical_holdout_excluded_from_all_stages(self):
        p=json.loads(json.dumps(PLAN))
        p["windows"]["calibration"]=["2025-07-01T00:00:00Z","2025-07-02T00:00:00Z"]
        with self.assertRaisesRegex(ValueError,"Historical holdout"):
            m.validate_plan(p,AS_OF)
        p=json.loads(json.dumps(PLAN))
        p["protocol"]["seed"]=43
        with self.assertRaisesRegex(ValueError,"predeclared"):
            m.validate_plan(p,AS_OF)

    def test_borrower_and_related_group_isolation_even_excluded_rows(self):
        a,b=row(1,2017),row(2,2019); b["applicant_key"]=a["applicant_key"]
        a["combined_income"]=""
        with self.assertRaisesRegex(ValueError,"Borrower overlap"):
            m.prepare(reader([a,b]),m.validate_plan(PLAN,AS_OF),AS_OF)
        a,b=row(1,2017),row(2,2019);b["related_group_key"]=a["related_group_key"]
        a[m.TARGET]=""
        with self.assertRaisesRegex(ValueError,"Related group overlap"):
            m.prepare(reader([a,b]),m.validate_plan(PLAN,AS_OF),AS_OF)

    def test_late_labels_and_incomplete_features_no_imputation(self):
        late,missing,immature,good=row(1),row(2),row(3),row(4)
        late["label_available_at"]="2019-11-05T00:00:00Z"
        missing["combined_income"]=""
        immature["outcome_observed_through"]="2018-01-01T00:00:00Z"
        p,c=m.prepare(reader([late,missing,immature,good]),m.validate_plan(PLAN,AS_OF),AS_OF)
        self.assertEqual(c["pre_final"]["train"]["late_label"],1)
        self.assertEqual(c["pre_final"]["train"]["incomplete_features"],1)
        self.assertEqual(c["pre_final"]["train"]["immature"],1)
        self.assertEqual(len(p["train"]),1)
        self.assertEqual(set(p["train"].columns),{*m.FEATURES,m.TARGET})
        self.assertFalse(any(c["adequate"].values()))
        self.assertNotIn("final",c["pre_final"])

    def test_late_features_and_unverified_target_rejected(self):
        r=row()
        r["country_available_at"]="2017-11-07T00:00:00Z"
        with self.assertRaisesRegex(ValueError,"Post-issuance"):
            m.prepare(reader([r]),m.validate_plan(PLAN,AS_OF),AS_OF)
        r=row();r["outcome_observed_through"]=""
        with self.assertRaisesRegex(ValueError,"Label chronology"):
            m.prepare(reader([r]),m.validate_plan(PLAN,AS_OF),AS_OF)

    def test_old_public_workbook_schema_and_missing_rights_refused(self):
        with self.assertRaisesRegex(ValueError,"strict|Strict"):
            m.prepare(csv.DictReader(io.StringIO("loan_issued_at,combined_income,has_default_within_12_months\n")),
                      m.validate_plan(PLAN,AS_OF),AS_OF)
        with self.assertRaisesRegex(ValueError,"Written permission"):
            m.validate_metadata({"synthetic":False,"source_kind":"public_workbook"})
        with self.assertRaisesRegex(ValueError,"Written permission"):
            m.validate_metadata({"synthetic":True})

    def test_cli_fails_before_csv_on_missing_authorization(self):
        with tempfile.TemporaryDirectory() as td:
            p=Path(td)
            metadata=p/"metadata.json";metadata.write_text('{"synthetic":true}')
            plan=p/"plan.json";plan.write_text(json.dumps(PLAN))
            cmd=[sys.executable,"-m","ml.bondora_independent","--csv",str(p/"never_open.csv"),
                 "--metadata",str(metadata),"--plan",str(plan),"--output",str(p/"out"),
                 "--expected-plan-sha256",m.digest(plan)]
            denied=subprocess.run(cmd,cwd=m.ROOT/"research",capture_output=True,text=True)
            self.assertEqual(denied.returncode,2)
            self.assertIn("Explicit authorized",denied.stderr)
            denied=subprocess.run(cmd+["--confirm-authorized-real-data"],cwd=m.ROOT/"research",capture_output=True,text=True)
            self.assertEqual(denied.returncode,2)
            self.assertIn("Written permission",denied.stderr)
            self.assertNotIn("FileNotFoundError",denied.stderr)
            self.assertFalse((p/"out").exists())

    def test_simplex_weight_arithmetic_only(self):
        # Mathematical predictions, not fitted model outputs or reported quality.
        p=np.array([[.25,.7],[.75,.3],[.2,.9],[.8,.1]])
        y=np.array([0,1,0,1])
        w=m.fit_weights(p,y)
        self.assertAlmostEqual(w.sum(),1.)
        self.assertTrue(np.all(w>=0))
        self.assertGreater(w[0],.99)

    def test_maturity_and_group_support_are_separate(self):
        records=[]
        for i in range(4):
            r=row(i+1)
            r[m.TARGET]=str(i%2)
            r["related_group_key"]=key(9000)
            records.append(r)
        bounds=m.validate_plan(PLAN,AS_OF)
        with patch.object(m,"MIN_CLASS",2),patch.object(m,"MIN_CLASS_GROUPS",2):
            _,c=m.prepare(reader(records),bounds,AS_OF)
        self.assertFalse(c["adequate"]["train"])

    def test_stage_orchestration_using_spy_predictors_no_ml_fit(self):
        # No model estimation: stage markers select predetermined probability values.
        events=[]
        parts={k:pd.DataFrame({**{n:[1.,1.] for n in m.NUM},
                  "country":[k,k],m.TARGET:[0,1]}) for k in m.FOLDS}
        class Spy:
            def __init__(self,n):self.n=n
            def fit(self,x,y):
                assert set(x.country)=={"train"}
                events.append(("fit",self.n))
                return self
            def predict_proba(self,x):
                stage=x.country.iloc[0]
                events.append(("predict",self.n,stage))
                p=np.array([.3,.7]) if self.n=="woe_logreg" else np.array([.45,.55])
                return np.column_stack((1-p,p))
        def weights(pred,y):
            assert all(e[2]=="weight" for e in events if e[0]=="predict")
            events.append(("weights",))
            return np.full(len(m.FAMILIES),1/len(m.FAMILIES))
        def calibrate(p,y):
            assert not any(e[0]=="predict" and e[2]=="final" for e in events)
            events.append(("calibration",))
            return lambda x:x
        def metrics(y,p):
            assert sum(e[0]=="calibration" for e in events)==2
            return {"fixture":"marker_only"}
        with patch.object(m,"_build_models",return_value={k:Spy(k) for k in m.FAMILIES}), \
             patch.object(m,"fit_weights",side_effect=weights),patch.object(m,"_calibrate",side_effect=calibrate), \
             patch.object(m,"_metrics",side_effect=metrics):
            result=m._experiment(parts)
        self.assertEqual(result["selected"],"woe_logreg")
        self.assertEqual(set(result["final"]),{"woe_logreg","logreg"})
        self.assertEqual({e[1] for e in events if e[0]=="predict" and e[2]=="final"},{"woe_logreg","logreg"})
        self.assertEqual(result["all_other_final_scores"],"not_computed")


if __name__=="__main__":
    unittest.main()
