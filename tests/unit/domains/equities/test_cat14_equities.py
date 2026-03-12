"""Tests for Category 14 equities feature additions."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from sibyl.domains.equities.extractor import EquitiesFeatureExtractor


@pytest.fixture
def extractor():
    return EquitiesFeatureExtractor()


class TestCat14FeatureNames:
    def test_new_features_registered(self, extractor):
        names = extractor.feature_names()
        for f in [
            "gross_profit_to_assets",
            "ebit_to_tev",
            "near_52w_high",
            "value_momentum_intersectional",
        ]:
            assert f in names, f"{f} missing"
