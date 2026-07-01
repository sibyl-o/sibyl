"""Crypto live-gate trial pre-registration at the tournament shadow flip (ADR-021).

Crypto challengers earn ``shadow_production`` via ``auto_promote_eligible`` (not the
retrain loop), so the live-gate trial must be FROZEN there — incumbent =
``spec.parent_model_id`` or ``crypto_v16b`` + its registry version — or the live
confirmation stays NO_PRE_REGISTRATION forever. These tests pin: the trial row is
written at the flip, a registration failure NEVER blocks the flip, and non-crypto
domains are untouched.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from sibyl.research.tournament import (
    ChallengerSpec,
    CryptoTournament,
    EquityTournament,
    LeaderboardEntry,
)


def _entry(name: str, *, mean_ic: float = 0.80) -> LeaderboardEntry:
    """Clears the crypto strict gates (baseline 0.75 + 0.02 delta, DSR/streak)."""
    return LeaderboardEntry(
        challenger_name=name,
        n_rounds=4,
        mean_ic=mean_ic,
        std_ic=0.05,
        ic_ir=2.0,
        deflated_sharpe=0.7,
        last_ic=mean_ic,
        consecutive_lead_rounds=4,
        eligible_for_shadow_soak=True,
        last_updated="2026-06-28T12:00:00+00:00",
        pred_std=0.23,
    )


class FakeRegistry:
    """Duck-typed registry: get() resolves entries, promote() records the flip."""

    def __init__(self, entries: dict[str, Any]) -> None:
        self.entries = entries
        self.promoted: list[tuple[str, str]] = []

    def get(self, model_id: str) -> Any:
        return self.entries.get(model_id)

    def promote(self, model_id: str, to_status: str) -> None:
        self.promoted.append((model_id, to_status))


class FakePreregDb:
    """Captures the promotion_trial_registry INSERT (ON CONFLICT DO NOTHING)."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.rows: list[tuple[Any, ...]] = []

    def execute_returning(
        self, query: str, params: tuple[Any, ...] | None = None
    ) -> tuple[Any, ...] | None:
        if self.fail:
            raise RuntimeError("PG down")
        assert params is not None
        self.rows.append(params)
        return (len(self.rows),)


@pytest.fixture
def crypto_tournament(tmp_path):  # noqa: ANN001, ANN201
    t = CryptoTournament(state_path=tmp_path / "tournament.json")
    t.register_challenger(ChallengerSpec(name="crypto_tft_v17", parent_model_id="crypto_v16b"))
    return t


def _registry() -> FakeRegistry:
    return FakeRegistry(
        {
            "crypto_tft_v17": SimpleNamespace(
                model_id="crypto_tft_v17", version=3, status="experimental"
            ),
            "crypto_v16b": SimpleNamespace(
                model_id="crypto_v16b", version=16, status="production"
            ),
        }
    )


def test_crypto_shadow_flip_pre_registers_live_trial(crypto_tournament) -> None:  # noqa: ANN001
    registry = _registry()
    db = FakePreregDb()

    decisions = crypto_tournament.auto_promote_eligible(
        [_entry("crypto_tft_v17")], registry, _prereg_db=db
    )

    assert decisions[0].promoted is True
    assert ("crypto_tft_v17", "shadow_production") in [
        (m, s) for m, s in registry.promoted
    ]
    assert len(db.rows) == 1
    params = db.rows[0]
    # (model_id, version, domain, metric_kind, ..., incumbent_id, incumbent_version)
    assert params[0] == "crypto_tft_v17"
    assert params[1] == 3  # the challenger's registry version
    assert params[2] == "crypto"
    assert params[3] == "brier"  # the entry-gate quantity, frozen into the trial
    assert params[9] == "crypto_v16b"  # FROZEN incumbent = spec.parent_model_id
    assert params[10] == 16  # ... at its registry version


def test_prereg_failure_never_blocks_the_flip(crypto_tournament) -> None:  # noqa: ANN001
    registry = _registry()
    db = FakePreregDb(fail=True)

    decisions = crypto_tournament.auto_promote_eligible(
        [_entry("crypto_tft_v17")], registry, _prereg_db=db
    )

    # The prereg INSERT raised, but the shadow flip already happened and stands.
    assert decisions[0].promoted is True
    assert ("crypto_tft_v17", "shadow_production") in registry.promoted


def test_incumbent_falls_back_to_crypto_v16b_when_spec_has_no_parent(tmp_path) -> None:  # noqa: ANN001
    t = CryptoTournament(state_path=tmp_path / "tournament.json")
    t.register_challenger(ChallengerSpec(name="crypto_mamba_v17", parent_model_id=""))
    registry = FakeRegistry(
        {
            "crypto_mamba_v17": SimpleNamespace(
                model_id="crypto_mamba_v17", version=1, status="experimental"
            ),
            "crypto_v16b": SimpleNamespace(
                model_id="crypto_v16b", version=16, status="production"
            ),
        }
    )
    db = FakePreregDb()

    decisions = t.auto_promote_eligible([_entry("crypto_mamba_v17")], registry, _prereg_db=db)

    assert decisions[0].promoted is True
    assert len(db.rows) == 1
    assert db.rows[0][9] == "crypto_v16b"
    assert db.rows[0][10] == 16


def test_non_crypto_domain_never_pre_registers_here(tmp_path) -> None:  # noqa: ANN001
    # Equities pre-registers in retrain_loop._pre_register_shadow_trial, not here.
    t = EquityTournament(state_path=tmp_path / "tournament.json", baseline_ic=0.139)
    t.register_challenger(ChallengerSpec(name="eq_variant", parent_model_id="equities_v7"))
    registry = FakeRegistry(
        {"eq_variant": SimpleNamespace(model_id="eq_variant", version=1, status="experimental")}
    )
    db = FakePreregDb()

    decisions = t.auto_promote_eligible(
        [_entry("eq_variant", mean_ic=0.18)], registry, _prereg_db=db
    )

    assert decisions[0].promoted is True
    assert db.rows == []  # no trial written from the equities tournament path
