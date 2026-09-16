"""Binary contract settlements cannot train an original-release scalar posterior."""

from datetime import UTC, datetime
from types import SimpleNamespace

import numpy as np
import pytest

from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert
from sibyl.domains.economics.bayesian_update_subscriber import BayesianUpdateSubscriber
from sibyl.domains.economics.parser import EconomicsContractParser
from sibyl.domains.economics.targets import CPI_MOM_TARGET
from sibyl.learning.settlement_bus import SettlementEvent


def _expert(target=""):
    return EconomicsBayesianExpert(
        model_type="test",
        domain="economics",
        n_draws=2,
        feature_names=["prior_cpi_mom"],
        regime_coef_draws=[np.zeros((2, 1))] * 2,
        regime_intercept_draws=[np.array([0.2, 0.2]), np.array([0.4, 0.4])],
        target_contract=target,
    )


@pytest.mark.parametrize(
    "ticker", ["KXCPI-26JUL-T0.3", "KXFEDDECISION-26SEP-H25", "KXFEDCOMBO-26SEP-0-T0"]
)
@pytest.mark.parametrize("target", ["", CPI_MOM_TARGET])
def test_subscriber_never_mutates_or_persists_a_target_from_binary_event(tmp_path, ticker, target):
    expert = _expert(target)
    initial = expert.regime_probs.copy()
    subscriber = BayesianUpdateSubscriber(
        SimpleNamespace(get_parser=EconomicsContractParser),
        SimpleNamespace(get_cached_features=lambda cid: {"prior_cpi_mom": 0.2}),
        expert,
        save_dir=tmp_path,
        save_every=1,
    )
    event = SettlementEvent(
        ticker, 0.8, True, 0, "yes", "economics", datetime.now(UTC), realized_value=0.4
    )
    subscriber.on_settlement(event)
    np.testing.assert_array_equal(expert.regime_probs, initial)
    assert expert._observation_count == 0
    assert not (tmp_path / "posterior.json").exists()


@pytest.mark.parametrize(
    "target,indicator",
    [("", "CPI"), ("", "FED_DECISION"), (CPI_MOM_TARGET, "GDP"), (CPI_MOM_TARGET, "")],
)
def test_direct_legacy_updater_also_refuses_exact_target_mixing(target, indicator):
    expert = _expert(target)
    initial = expert.regime_probs.copy()
    expert.on_observation(1.0, 0.8, indicator=indicator)
    np.testing.assert_array_equal(expert.regime_probs, initial)
    assert expert._observation_count == 0


@pytest.mark.parametrize("expert_indicator", ["CPI", "FED_DECISION", "FED_COMBO"])
def test_legacy_expert_indicator_cannot_be_bypassed_by_omitting_update_indicator(expert_indicator):
    expert = _expert()
    expert.indicator = expert_indicator
    initial = expert.regime_probs.copy()
    expert.on_observation(1.0, 0.8)
    np.testing.assert_array_equal(expert.regime_probs, initial)
    assert expert._observation_count == 0
