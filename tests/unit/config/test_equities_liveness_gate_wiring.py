"""Which equities configs arm the price-liveness gate, and which must not.

The gate (``domains/equities/data/universe.py::LivenessGate``) removes
corroborated-dead and peer-lagging names from the ranking universe. That is
correct for a SERVING cross-section and actively harmful for a FIT one:
dropping delisted names from a training or backtest universe makes survivorship
bias WORSE, which is the opposite-direction defect the module docstring warns
about.

The mapping is therefore a correctness contract, not a preference, so it is
pinned here rather than left to whoever edits a TOML next. The classification is
exhaustive: a new config carrying a ``[domains.equities]`` section fails until
someone decides which side it is on.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

CONFIGS_DIR = Path(__file__).resolve().parents[3] / "configs"

#: Configs whose equities universe reaches a RANKING or ORDER decision. v7 is a
#: cross-sectional ranker, so a frozen price series both misranks its own name
#: and displaces every name below it; a delisted name cannot be filled at all.
_SERVING: frozenset[str] = frozenset(
    {
        "paper_equities.toml",  # 252d backbone soak — scores the v7 universe per cycle
        "paper_equities_30d.toml",  # horizon variants: same scorer, different hold
        "paper_equities_60d.toml",
        "paper_equities_90d.toml",
        "paper_equities_120d.toml",
        "paper_equities_250d.toml",
        "paper_equities_alpaca.toml",  # disabled Alpaca-direct fallback, still a scorer
        "paper_equities_v8c.toml",  # shadow model — must match production's universe
        "paper_public.toml",  # Public.com paper trader, domain = equities
        "paper_all_venues.toml",  # multi-domain paper; equities routes to Alpaca
    }
)

#: Configs whose ``[domains.equities]`` section feeds a FIT, an evaluation, or a
#: promotion decision rather than a live cross-section.
_FIT: frozenset[str] = frozenset(
    {
        # NOT the SibylConfig domains table at all — this is the autopilot
        # retrain/promotion gate (min_improvement_pct, backtest_window_days,
        # live_gate_mode), read by its own loader. Same section NAME, different
        # thing, and it drives training + backtest evaluation.
        "autopilot.toml",
    }
)

#: Fit-side configs with no ``[domains.equities]`` section, checked separately so
#: the key cannot appear under some other section either.
_FIT_NO_DOMAIN_SECTION: frozenset[str] = frozenset({"backtest_sweep_equities.toml"})

_GATE_KEYS = ("require_live_prices", "max_price_staleness_days", "max_stale_fraction")


def _load(name: str) -> dict:
    return tomllib.loads((CONFIGS_DIR / name).read_text())


def _configs_with_equities_domain() -> list[str]:
    found = []
    for path in sorted(CONFIGS_DIR.glob("*.toml")):
        raw = tomllib.loads(path.read_text())
        if isinstance(raw.get("domains"), dict) and "equities" in raw["domains"]:
            found.append(path.name)
    return found


@pytest.mark.parametrize("name", sorted(_SERVING))
def test_serving_configs_arm_the_gate(name: str) -> None:
    """A live/paper ranking must not rank a name whose price stopped."""
    equities = _load(name)["domains"]["equities"]
    assert equities.get("require_live_prices") is True, (
        f"{name} forms a v7 cross-section but does not require live prices"
    )


@pytest.mark.parametrize("name", sorted(_FIT))
def test_fit_configs_leave_the_gate_off(name: str) -> None:
    """Dropping delisted names from a FIT universe worsens survivorship bias."""
    equities = _load(name)["domains"]["equities"]
    for key in _GATE_KEYS:
        assert key not in equities, f"{name} is a fit/eval path and must not carry {key}"


@pytest.mark.parametrize("name", sorted(_FIT_NO_DOMAIN_SECTION))
def test_backtest_configs_never_mention_the_gate(name: str) -> None:
    text = (CONFIGS_DIR / name).read_text()
    for key in _GATE_KEYS:
        assert key not in text, f"{name} is a backtest sweep and must not carry {key}"


def test_every_equities_config_is_classified() -> None:
    """Exhaustive by construction — a new config cannot land unclassified."""
    assert set(_configs_with_equities_domain()) == _SERVING | _FIT


def test_the_gate_key_survives_config_loading() -> None:
    """The key is only useful if it reaches the consumer.

    ``[domains.<name>]`` is the one config table that keeps unrecognised keys
    (they land in ``DomainConfig.extra`` and are forwarded to the plugin's
    ``configure()``), which is why the gate is declared there and not under
    ``[strategy.equities_value]`` — that table is strict-validated against a
    dataclass and would reject it.
    """
    from sibyl.config.loader import _build_domain_config

    cfg = _build_domain_config(_load("paper_equities.toml")["domains"]["equities"])
    assert cfg.extra["require_live_prices"] is True


def test_the_gate_key_builds_a_gate() -> None:
    """End-to-end on the real config: keys → LivenessGate with live defaults."""
    from sibyl.domains.equities.data.universe import EquityUniverse

    equities = _load("paper_equities.toml")["domains"]["equities"]
    universe = EquityUniverse.from_config({"tickers": ["AAPL"], **equities})
    assert universe.liveness is not None
    assert universe.liveness.data_dir == "data/equities"
    assert universe.liveness.min_outage_cluster == 3
    assert universe.liveness.max_stale_fraction == 0.05
