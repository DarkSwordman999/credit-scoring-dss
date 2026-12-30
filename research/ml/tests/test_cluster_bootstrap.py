"""Pure arithmetic fixtures and integration contracts, not statistical evidence."""
import json
import unittest
from unittest.mock import patch

import numpy as np

from ml import cluster_bootstrap as b
from ml import local_baseline as m
from ml.tests import test_local_baseline as fixtures
from ml.tests.test_local_baseline import PLAN, AS_OF, reader, row


class BootstrapArithmetic(unittest.TestCase):
    def test_weighted_ties_match_repeated_rows(self):
        y = np.array([0,1,1,0,1,0])
        p = np.array([.1,.2,.2,.4,.4,.7])
        w = np.array([3,3,1,0,2,2])
        r = b._Prediction(p,True,y).evaluate(w,True)
        y2 = np.repeat(y,w)
        p2 = np.repeat(p,w)
        expected = m._rank_report(y2,p2,True,False)
        for k in ("auc","gini","ks","brier","predicted_observed_ratio"):
            self.assertAlmostEqual(r[k],expected[k])
        self.assertAlmostEqual(r["calibration_slope"],expected["calibration_fit"]["slope"],places=5)

    def test_identical_models_have_zero_paired_delta_and_no_ids(self):
        codes = np.repeat(np.arange(120),2)
        y = np.tile([0,1],120)
        p = np.linspace(.1,.8,len(y))
        predictions = {"expert_card/raw":(p,True),"candidate/raw":(p.copy(),True),
                       "rules/raw":(np.rint(p*3),False)}
        # The full predeclared rank bootstrap runs, but slope is intentionally
        # disabled here to cover the resource-limit path without lengthy math.
        with patch.object(b,"MAX_SLOPE_WORK",0):
            a = b.paired_cluster_intervals(y,codes,predictions)
            again = b.paired_cluster_intervals(y,codes,predictions)
        self.assertEqual(a,again)
        self.assertEqual(a["requested_replicates"],2000)
        self.assertEqual(a["completed_replicates"],2000)
        metrics=a["paired_delta_vs_expert"]["candidate/raw"]["metrics"]
        self.assertEqual(metrics["auc"]["ci95"],[0.,0.])
        self.assertEqual(metrics["brier"]["ci95"],[0.,0.])
        self.assertEqual(metrics["calibration_slope"]["reason"],"predeclared_slope_work_limit")
        self.assertEqual(a["models"]["rules/raw"]["brier"]["reason"],"not_probability")
        payload=json.dumps(a,allow_nan=False)
        self.assertNotIn("applicant_key",payload)
        self.assertNotIn("resamples",payload)

    def test_draw_repeats_whole_cluster_not_individual_rows(self):
        class Draw:
            def integers(self, low, high, size):
                # Draw applicant 0 twice; both of its rows must be retained twice.
                self.args = (low,high,size)
                return np.array([0,0])
        draw=Draw()
        y=np.array([0,1,0,1])
        codes=np.array([0,0,1,1])
        p=np.array([.1,.2,.9,.8])
        with patch.object(b,"REPLICATES",1),patch.object(b,"MIN_VALID",1), \
             patch.object(b,"MIN_CLUSTERS",2),patch.object(b,"MIN_CLASS_CLUSTERS",1), \
             patch.object(b,"MIN_REPLICATE_CLASS_CLUSTERS",1),patch.object(b.np.random,"default_rng",return_value=draw):
            r=b.paired_cluster_intervals(y,codes,{"expert_card/raw":(p,True)})
        self.assertEqual(draw.args,(0,2,2))
        self.assertEqual(r["models"]["expert_card/raw"]["auc"]["ci95"],[1.,1.])

    def test_support_uses_clusters_not_application_rows(self):
        y = np.tile([0,1],500)
        c = np.zeros(len(y),dtype=int)
        p = np.linspace(.1,.9,len(y))
        r = b.paired_cluster_intervals(y,c,{"expert_card/raw":(p,True)})
        self.assertEqual(r["status"],"insufficient_independent_cluster_support")
        self.assertEqual(r["models"]["expert_card/raw"]["auc"]["valid_replicates"],0)
        self.assertIsNone(r["models"]["expert_card/raw"]["auc"]["ci95"])
        self.assertNotIn("applicant_clusters",r)

    def test_unstable_and_rank_resource_budget_null(self):
        y = np.tile([0,1],120)
        c = np.repeat(np.arange(120),2)
        p = np.full(len(y),.5)
        with patch.object(b,"MAX_RANK_WORK",1):
            r=b.paired_cluster_intervals(y,c,{"expert_card/raw":(p,True)})
        self.assertEqual(r["status"],"predeclared_rank_work_limit")
        self.assertIsNone(r["models"]["expert_card/raw"]["auc"]["ci95"])
        with patch.object(b,"REPLICATES",20),patch.object(b,"MIN_VALID",18):
            r=b.paired_cluster_intervals(y,c,{"expert_card/raw":(p,True)})
        self.assertIsNone(r["models"]["expert_card/raw"]["calibration_slope"]["ci95"])
        self.assertEqual(r["models"]["expert_card/raw"]["calibration_slope"]["valid_replicates"],0)
        self.assertEqual(r["models"]["expert_card/raw"]["auc"]["ci95"],[.5,.5])

    def test_interval_requires_paired_valid_repetitions(self):
        with patch.object(b,"MIN_VALID",3):
            r=b._interval([1.,None,2.],1.,"")
        self.assertIsNone(r["ci95"])
        self.assertEqual(r["valid_replicates"],2)

    def test_cluster_codes_only_in_test(self):
        one,two=row(1,2025),row(2,2025)
        two["applicant_key"]=one["applicant_key"]
        parts,_=m.prepare_rows(reader([one,two]),AS_OF,m._plan(PLAN))
        self.assertEqual(parts["test"]["_cluster"].tolist(),[0,0])
        self.assertNotIn("applicant_key",parts["test"])
        self.assertNotIn("_cluster",parts["train"])
        self.assertNotIn("_cluster",m.FEATURES)

    def test_plan_rejects_modified_seed_and_legacy_schema(self):
        plan = json.loads(json.dumps(PLAN))
        plan["bootstrap"]["seed"] += 1
        with self.assertRaisesRegex(ValueError,"predeclared bootstrap"):
            m._plan(plan)
        plan = json.loads(json.dumps(PLAN))
        plan["schema_version"] = 1
        with self.assertRaisesRegex(ValueError,"bootstrap plan"):
            m._plan(plan)

    def test_pipeline_frozen_predictions_and_aggregate_only(self):
        parts=fixtures.NumericalFixtures().fixture()
        # Reduced repetition for a test-only verification of the pipeline wiring.
        with patch.object(b,"REPLICATES",20),patch.object(b,"MIN_VALID",18):
            point,report=m.evaluate_parts(parts,"none",return_intervals=True)
        self.assertEqual(set(report["models"]),{k+"/raw" for k in point})
        self.assertEqual(report["models"]["expert_card/raw"]["auc"]["estimate"],
                         point["expert_card"]["raw"]["auc"])
        self.assertEqual(report["paired_delta_vs_expert"]["logreg_same_14/raw"]["reference"],"expert_card/raw")
        self.assertNotIn('"_cluster"',json.dumps(report,allow_nan=False))


if __name__ == "__main__":
    unittest.main()
