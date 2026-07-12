import importlib.util
import sys
from pathlib import Path

import pandas as pd

_SPEC = importlib.util.spec_from_file_location(
    "haudit", Path("scripts/audit_cohort_horizon_encoding.py")
)
haudit = importlib.util.module_from_spec(_SPEC)
# dataclasses(frozen=True) looks up sys.modules during decoration; the module
# must be registered before exec_module or Python 3.13 raises AttributeError.
sys.modules["haudit"] = haudit
_SPEC.loader.exec_module(haudit)


def test_tenor_tracks_label_horizon_when_encoded():
    df = pd.DataFrame(
        {
            "expiry_days": [1, 1, 7, 7, 30, 30],
            "tte_days": [1, 1, 7, 7, 30, 30],
            "other_feat": [0.1, 0.2, 0.1, 0.2, 0.1, 0.2],
        }
    )
    rep = haudit.horizon_encoded(df, ["tte_days", "other_feat"])
    assert rep.has_tenor_feature is True
    assert "tte_days" in rep.tenor_feature_names
    assert rep.tenor_varies_with_label_horizon is True


def test_tenor_flat_across_horizons_is_the_bug():
    df = pd.DataFrame(
        {
            "expiry_days": [1, 1, 7, 7, 30, 30],
            "tte_days": [5, 5, 5, 5, 5, 5],  # constant — does NOT track the label
            "other_feat": [0.1, 0.2, 0.1, 0.2, 0.1, 0.2],
        }
    )
    rep = haudit.horizon_encoded(df, ["tte_days", "other_feat"])
    assert rep.tenor_varies_with_label_horizon is False
