"""Contract checks only. The empirical experiment reads exclusively real ODS rows."""
import numpy as np
import pandas as pd
import pytest
from ml.bki_data import COLUMNS,EXTRA,PAY,FLAGS,aggregate_sequence,aggregate_for_schema,schema_kind

def test_payment_order_invariance_and_missing_bin():
    a={c:1 for c in COLUMNS+EXTRA};a.update(id=1,rn=1)
    for k in FLAGS:a[k]=0
    a.update({c:(1 if i<3 else 2) for i,c in enumerate(PAY)})
    d=pd.DataFrame([a])
    x=aggregate_sequence(d)
    assert x.loc[1,"seq_longest_max_6"]==3
    assert x.loc[1,"seq_adjacent_equal_6"]==pytest.approx(.8)
    d[PAY]=d[PAY].replace({1:41,2:17})
    y=aggregate_sequence(d)
    assert y.loc[1,"seq_adjacent_equal_6"]==x.loc[1,"seq_adjacent_equal_6"]
    assert y.loc[1,"seq_longest_max_6"]==x.loc[1,"seq_longest_max_6"]
    aligned,unexpected=aggregate_for_schema(d,list(x.columns))
    assert aligned.index.tolist()==[1] and np.isfinite(aligned.to_numpy()).all()
    assert unexpected and schema_kind(x.columns)==(True,True,True)
    with pytest.raises(ValueError):aggregate_for_schema(d.drop(columns=EXTRA[0]),list(x.columns))
    with pytest.raises(ValueError):aggregate_for_schema(d,[*x.columns,"nonexistent_numeric"])
