"""Pure partition contracts; no synthetic training or validation metrics."""
import numpy as np
from ml.bki_scale import masks,TRAIN_RESIDUES,TEST_RESIDUE,TRAIN_END,VALID_END,CAL_END

def test_independent_residues_and_exact_boundaries():
    # Generated integer identifiers only check split logic, not any model or outcome.
    ids=np.array([i for k in (0,TRAIN_END,VALID_END,CAL_END) for i in range(k,k+10)])
    parts=masks(ids)
    assert np.max(np.sum(list(parts.values()),axis=0))==1
    for name in ("train","validation","calibration"):
        assert set(ids[parts[name]]%10)==set(TRAIN_RESIDUES)
    assert set(ids[parts["test"]]%10)=={TEST_RESIDUE}
    assert ids[parts["train"]].max()<ids[parts["validation"]].min()
    assert ids[parts["validation"]].max()<ids[parts["calibration"]].min()
    assert ids[parts["calibration"]].max()<ids[parts["test"]].min()
