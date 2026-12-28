import numpy as np
import unittest
from ml.group_audit import audit,wilson


class GroupAuditTest(unittest.TestCase):
 def test_equal_threshold_and_counts(self):
    # Deterministic unit-test fixture, not credit research data.
    y=[0,0,1,1,0,1,1,0]
    p=[.1,.7,.2,.9,.8,.9,.8,.1]
    g=["a"]*4+["b"]*4
    result=audit(y,p,g,.5,min_rows=4,min_class=1)
    assert result["groups"]["a"]["true_positive_rate"]["value"]==.5
    assert result["groups"]["b"]["true_positive_rate"]["value"]==1
    assert result["descriptive_gaps"]["true_positive_rate_max_minus_min"]==.5
    assert result["overall"]["tp"]==3
    assert result["overall"]["fp"]==2
    assert audit(y,p,g,.5,min_rows=5)["suppressed"]==8
    assert wilson(0,0) is None
    with self.assertRaises(ValueError):audit(y,[np.nan]*8,g,.5)
