"""KXCPI MoM strikes and KXFEDDECISION outcome codes get NO prediction (#2593 step 1,
#2594 step 3).

KXCPI ``-T{X}`` settles on the month-over-month CPI change ("increases by more than 0.2%
(single-decimal) in October 2026"), and every CPI pricing path is year-over-year: the
per-indicator expert (``train_economics_cpi.R:128-136``), the distribution model and
``_predict_cpi``. On gmk all 15,744 of 15,744 KXCPI DIAGNOSTIC lines in 48h read
0.9800. KXFEDDECISION ``H{N>0}``/``C{N}`` are parsed as the wrong event (every ``H`` is
"hold", C25 is 625bp), and ``H0`` is meeting-blind: 26OCT-H0 and 26DEC-H0 both read
0.5486 on gmk while the venue priced them at 86-87 and 22-26.

The fixtures are venue-shaped (``KXCPI-26OCT-T0.2`` is strike_type ``greater``, floor
0.2) and go through the real parser, model, plugin, registry and strategy. Network is
never touched: ``get_prediction_context`` is stubbed wherever the plugin is used.
"""

from __future__ import annotations

import json
import logging
import shutil
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

import sibyl.domains.base as base_mod
from sibyl.domains.economics import model as model_mod
from sibyl.domains.economics.model import EconomicsPredictionModel
from sibyl.domains.economics.parser import EconomicsContractParser

# getattr, so this file still COLLECTS on a tree without the class and each test fails
# on its own assertion (red-first evidence), not on an ImportError.
PredictionRefusedError: Any = getattr(base_mod, "PredictionRefusedError", None)

REPO = Path(__file__).resolve().parents[4]
ARTIFACTS = REPO / "models" / "economics_bayesian_v3"

CPI_STRIKES = [
    "KXCPI-26SEP-T0.1",
    "KXCPI-26SEP-T0.2",
    "KXCPI-26SEP-T0.3",
    "KXCPI-26OCT-T0.1",
    "KXCPI-26OCT-T0.2",
    "KXCPI-26OCT-T0.3",
]
FED_REFUSED = [
    "KXFEDDECISION-26DEC-H0",
    "KXFEDDECISION-26DEC-H25",
    "KXFEDDECISION-26DEC-H26",
    "KXFEDDECISION-26DEC-C25",
    "KXFEDDECISION-26DEC-C26",
    "KXFEDDECISION-26OCT-H0",
]
GDP_LADDER = ["KXGDP-26OCT30-T1.0", "KXGDP-26OCT30-T2.0", "KXGDP-26OCT30-T3.0"]
PAYROLLS_LADDER = [
    "KXPAYROLLS-26OCT-T25000",
    "KXPAYROLLS-26OCT-T50000",
    "KXPAYROLLS-26OCT-T100000",
]

# Plausible levels for every input the three artifacts and the global expert read, so
# the per-indicator EXPERT path (the live path) prices rather than a fallback.
_FEATURES: dict[str, float] = {
    "prior_gdp_qoq": 2.0,
    "yield_curve": 0.5,
    "ism_pmi": 100.0,
    "icsa_level": 230.0,
    "hy_spread": 3.2,
    "vix": 17.0,
    "prior_payrolls_k": 150.0,
    "icsa_4wk_avg": 225.0,
    "icsa_change_4w": 2.0,
    "mfg_employment": 12800.0,
    "dxy": 120.0,
    "unemployment_level": 4.2,
    "fed_funds_rate": 4.1,
    "yield_10y": 4.2,
    "yield_2y": 3.7,
    "rate_momentum": -0.25,
    "vix_change_7d": 0.0,
    "days_to_fomc": 20.0,
    "is_fomc_week": 0.0,
    "breakeven_10y": 2.3,
    "breakeven_5y5y": 2.2,
    "prior_cpi_yoy": 2.9,
    "prior_unemployment": 4.2,
    "gdpnow_estimate": 2.0,
    "ism_change": 0.0,
    "rate_trend_90d": 0.0,
    "breakeven_change_30d": 0.0,
    "cpinow_estimate": 2.9,
    "dxy_change_30d": 0.0,
    "surprise_direction": 0.0,
}

_PARSER = EconomicsContractParser()


@pytest.fixture(autouse=True)
def _fresh_refusal_log():
    logged = getattr(model_mod, "_REFUSAL_LOGGED", None)
    if logged is not None:
        logged.clear()
    yield
    if logged is not None:
        logged.clear()


@pytest.fixture(params=["artifacts", "no_artifacts"])
def model(request) -> EconomicsPredictionModel:
    """The gmk configuration (v3 artifacts) and the bare fallbacks-only model."""
    if request.param == "artifacts":
        return EconomicsPredictionModel(model_dir=str(ARTIFACTS))
    return EconomicsPredictionModel()


def _expert_model() -> EconomicsPredictionModel:
    m = EconomicsPredictionModel(model_dir=str(ARTIFACTS))
    m._extractor.extract = lambda *a, **k: dict(_FEATURES)  # type: ignore[method-assign]
    return m


def _assert_no_prediction(call) -> PredictionRefusedError:
    try:
        out = call()
    except Exception as exc:  # noqa: BLE001 - the type is asserted below
        assert PredictionRefusedError is not None and isinstance(exc, PredictionRefusedError), (
            f"expected PredictionRefusedError, got {type(exc).__name__}: {exc}"
        )
        return exc
    pytest.fail(f"a prediction was returned: {out!r:.200}")


# ── the venue shape the fixtures claim ─────────────────────────────────────────────


def test_the_fixture_is_venue_shaped():
    meta = _PARSER.parse("KXCPI-26OCT-T0.2")
    assert meta is not None
    assert meta.extra["indicator"] == "CPI"
    assert meta.extra["direction"] == "above"  # strike_type "greater"
    assert meta.extra["threshold"] == 0.2  # floor_strike 0.2


# ── KXCPI: no prediction from any entry point ──────────────────────────────────────


@pytest.mark.parametrize("cid", CPI_STRIKES)
def test_a_kxcpi_mom_strike_gets_no_prediction_from_predict_full(model, cid):
    exc = _assert_no_prediction(lambda: model.predict_full(cid, _PARSER.parse(cid)))
    assert "unit_mismatch" in exc.reason
    assert "cpi_mom_pct" in exc.reason


@pytest.mark.parametrize("cid", ["KXCPI-26OCT-T0.2"])
def test_a_kxcpi_mom_strike_gets_no_prediction_from_predict(model, cid):
    # predict() is the base-class wrapper with a 0.5 default; it must not apply it.
    _assert_no_prediction(lambda: model.predict(cid, _PARSER.parse(cid)))


def test_the_expert_path_cannot_price_kxcpi_even_with_full_features():
    m = _expert_model()
    _assert_no_prediction(
        lambda: m.predict_full("KXCPI-26OCT-T0.2", _PARSER.parse("KXCPI-26OCT-T0.2"))
    )


@pytest.mark.parametrize("path", ["expert", "distribution", "rule"])
def test_no_yoy_fallback_can_price_kxcpi(path, monkeypatch):
    """Knock out every path but one; the survivor still must not price."""
    m = EconomicsPredictionModel(model_dir=str(ARTIFACTS))
    m._extractor.extract = lambda *a, **k: dict(_FEATURES)  # type: ignore[method-assign]
    if path != "expert":
        m._per_indicator_experts.pop("CPI", None)
    if path != "distribution":
        m._distribution_model = None
    m._bayesian_expert = None
    _assert_no_prediction(
        lambda: m.predict_full("KXCPI-26OCT-T0.2", _PARSER.parse("KXCPI-26OCT-T0.2"))
    )


def test_a_refused_contract_caches_no_features():
    m = _expert_model()
    _assert_no_prediction(
        lambda: m.predict_full("KXCPI-26OCT-T0.2", _PARSER.parse("KXCPI-26OCT-T0.2"))
    )
    assert m.get_cached_features("KXCPI-26OCT-T0.2") is None


# ── KXFEDDECISION ──────────────────────────────────────────────────────────────────


@pytest.mark.parametrize("cid", FED_REFUSED)
def test_a_fed_decision_contract_gets_no_prediction(model, cid):
    exc = _assert_no_prediction(lambda: model.predict_full(cid, _PARSER.parse(cid)))
    assert "fed_decision_code_unverified" in exc.reason
    assert f"code={cid.rsplit('-', 1)[-1]}" in exc.reason


def test_h0_was_meeting_blind_which_is_why_it_is_refused(monkeypatch):
    """The evidence for the H0 decision, pinned: with the gate lifted, the OCT and DEC
    hold contracts get one identical price, so the path cannot be pricing either
    meeting's hold. (gmk: both 0.5486 against a venue at 86-87 and 22-26.)"""
    m = _expert_model()
    monkeypatch.setattr(model_mod, "_VERIFIED_FED_DECISION_CODES", frozenset({"H0"}))
    oct_ = m.predict_full("KXFEDDECISION-26OCT-H0", _PARSER.parse("KXFEDDECISION-26OCT-H0"))
    dec = m.predict_full("KXFEDDECISION-26DEC-H0", _PARSER.parse("KXFEDDECISION-26DEC-H0"))
    assert oct_["probability"] == dec["probability"]


def test_the_verified_code_set_is_the_gate(monkeypatch):
    """Control: H0 prices once listed as verified, and only H0 (H25 stays refused)."""
    m = _expert_model()
    monkeypatch.setattr(model_mod, "_VERIFIED_FED_DECISION_CODES", frozenset({"H0"}))
    out = m.predict_full("KXFEDDECISION-26DEC-H0", _PARSER.parse("KXFEDDECISION-26DEC-H0"))
    assert 0.0 < out["probability"] < 1.0
    _assert_no_prediction(
        lambda: m.predict_full("KXFEDDECISION-26DEC-H25", _PARSER.parse("KXFEDDECISION-26DEC-H25"))
    )


# ── one WARNING per contract per process ───────────────────────────────────────────


def test_the_reason_is_logged_once_per_contract_not_per_cycle(caplog):
    m = _expert_model()
    with caplog.at_level(logging.WARNING, logger="sibyl.domains.economics.model"):
        for _ in range(3):
            for cid in ("KXCPI-26OCT-T0.2", "KXFEDDECISION-26DEC-H25"):
                _assert_no_prediction(lambda cid=cid: m.predict_full(cid, _PARSER.parse(cid)))
    lines = [r for r in caplog.records if "ECON_PRICING_REFUSED" in r.getMessage()]
    assert len(lines) == 2
    assert all(r.levelno == logging.WARNING for r in lines)
    assert {r.getMessage().split("contract=")[1].split()[0] for r in lines} == {
        "KXCPI-26OCT-T0.2",
        "KXFEDDECISION-26DEC-H25",
    }


def test_the_once_per_process_log_spans_model_instances(caplog):
    """plugin.configure() rebuilds the model; the reason is still logged once."""
    with caplog.at_level(logging.WARNING, logger="sibyl.domains.economics.model"):
        for _ in range(2):
            m = EconomicsPredictionModel()
            _assert_no_prediction(
                lambda m=m: m.predict_full("KXCPI-26OCT-T0.2", _PARSER.parse("KXCPI-26OCT-T0.2"))
            )
    assert sum("ECON_PRICING_REFUSED" in r.getMessage() for r in caplog.records) == 1


# ── the unit gate compares UNITS (not a ticker hack) ──────────────────────────────


def test_a_kxcpi_strike_prices_once_every_path_declares_mom(monkeypatch):
    """Control: declare cpi_mom_pct on every CPI path and the same contract prices."""
    m = _expert_model()
    m._per_indicator_experts["CPI"].target_unit = "cpi_mom_pct"
    monkeypatch.setitem(model_mod._DISTRIBUTION_TARGET_UNIT, "CPI", "cpi_mom_pct")
    monkeypatch.setitem(model_mod._RULE_BASED_TARGET_UNIT, "CPI", "cpi_mom_pct")
    m._bayesian_expert.target_unit = "cpi_mom_pct"
    out = m.predict_full("KXCPI-26OCT-T0.2", _PARSER.parse("KXCPI-26OCT-T0.2"))
    assert 0.0 < out["probability"] < 1.0


@pytest.mark.parametrize(
    "left_yoy",
    ["per_indicator_expert", "distribution_model", "rule_based", "global_bayesian_blend"],
)
def test_one_mismatched_path_is_enough_to_refuse(monkeypatch, left_yoy):
    """Every path but ``left_yoy`` declares MoM; that one path alone refuses."""
    m = _expert_model()
    if left_yoy != "per_indicator_expert":
        m._per_indicator_experts["CPI"].target_unit = "cpi_mom_pct"
    if left_yoy != "distribution_model":
        monkeypatch.setitem(model_mod._DISTRIBUTION_TARGET_UNIT, "CPI", "cpi_mom_pct")
    if left_yoy != "rule_based":
        monkeypatch.setitem(model_mod._RULE_BASED_TARGET_UNIT, "CPI", "cpi_mom_pct")
    if left_yoy != "global_bayesian_blend":
        m._bayesian_expert.target_unit = "cpi_mom_pct"
    exc = _assert_no_prediction(
        lambda: m.predict_full("KXCPI-26OCT-T0.2", _PARSER.parse("KXCPI-26OCT-T0.2"))
    )
    assert f"'{left_yoy}'" in exc.reason
    others = {"per_indicator_expert", "distribution_model", "rule_based", "global_bayesian_blend"}
    assert not any(f"'{o}'" in exc.reason for o in others - {left_yoy})


def test_the_cpi_artifact_declares_yoy_and_an_artifact_key_wins(tmp_path):
    from sibyl.domains.economics.bayesian_expert import EconomicsBayesianExpert

    src = ARTIFACTS / "bayesian" / "per_indicator" / "cpi"
    assert EconomicsBayesianExpert.load(src).target_unit == "cpi_yoy_pct"
    dst = tmp_path / "cpi"
    shutil.copytree(src, dst)
    art = json.loads((dst / "posterior.json").read_text())
    art["target_unit"] = "cpi_mom_pct"
    (dst / "posterior.json").write_text(json.dumps(art))
    loaded = EconomicsBayesianExpert.load(dst)
    assert loaded.target_unit == "cpi_mom_pct"
    loaded.save(tmp_path / "round")
    assert EconomicsBayesianExpert.load(tmp_path / "round").target_unit == "cpi_mom_pct"


# ── must-survive controls ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("ladder", [GDP_LADDER, PAYROLLS_LADDER], ids=["gdp", "payrolls"])
@pytest.mark.parametrize("make", ["expert", "fallback"])
def test_gdp_and_payrolls_still_price_monotone_in_the_strike(ladder, make):
    m = _expert_model() if make == "expert" else EconomicsPredictionModel(model_dir=str(ARTIFACTS))
    probs = [m.predict_full(c, _PARSER.parse(c))["probability"] for c in ladder]
    assert all(0.0 < p < 1.0 for p in probs)
    assert all(a >= b for a, b in zip(probs, probs[1:], strict=False)), probs
    assert len(set(probs)) > 1, probs
    if make == "expert":
        indicator = _PARSER.parse(ladder[0]).extra["indicator"].lower()
        model_type = m.predict_full(ladder[0], _PARSER.parse(ladder[0]))["model_type"]
        assert model_type == f"per_indicator_bayesian_{indicator}"


@pytest.mark.parametrize(
    "cid", ["KXLCPIMAXYOY-27-P3", "KXFEDCOMBO-26DEC-0-T0", "KXRATECUTCOUNT-26DEC31-T2"]
)
def test_other_economics_series_are_not_gated_here(cid):
    """Out of scope for this PR: these keep their current behaviour."""
    m = EconomicsPredictionModel()
    out = m.predict_full(cid, _PARSER.parse(cid))
    assert 0.0 < out["probability"] < 1.0


# ── callers: no signal, no default price ──────────────────────────────────────────


def _registry_with_economics():
    from sibyl.domains.economics.plugin import EconomicsDomainPlugin
    from sibyl.domains.registry import DomainRegistry

    plugin = EconomicsDomainPlugin(model_dir=str(ARTIFACTS))
    plugin.get_prediction_context = lambda metadata: {}  # type: ignore[method-assign]
    # Full features, so the quality gate's NaN check is never what blocks: on the old
    # tree a starved vector made the strategy return None for the wrong reason.
    plugin.get_model()._extractor.extract = lambda *a, **k: dict(_FEATURES)  # type: ignore[attr-defined]
    reg = DomainRegistry()
    reg.register(plugin)
    return reg, plugin


@pytest.mark.parametrize(
    "cid",
    [
        "KXCPI-26OCT-T0.2",
        "KXFEDDECISION-26DEC-H25",
        "KXFEDDECISION-26DEC-C25",
        "KXFEDDECISION-26DEC-H0",
    ],
)
def test_the_plugin_model_refuses(cid):
    _, plugin = _registry_with_economics()
    meta = plugin.get_parser().parse(cid)
    _assert_no_prediction(lambda: plugin.get_model().predict_full(cid, meta))


@pytest.mark.parametrize("cid", ["KXCPI-26OCT-T0.2", "KXFEDDECISION-26DEC-H25"])
def test_the_directional_strategy_gets_no_prediction_and_logs_no_error(cid, caplog):
    from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

    reg, _ = _registry_with_economics()
    strat = DirectionalStrategy(config=DirectionalConfig(use_meta_labeling=False), registry=reg)
    with caplog.at_level(logging.WARNING):
        assert strat._get_prediction(cid) is None
        assert strat._get_prediction(cid) is None
    assert not [r for r in caplog.records if "Prediction failed" in r.getMessage()]


def test_the_directional_strategy_still_predicts_gdp():
    from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

    reg, _ = _registry_with_economics()
    strat = DirectionalStrategy(config=DirectionalConfig(use_meta_labeling=False), registry=reg)
    pred = strat._get_prediction("KXGDP-26OCT30-T2.0")
    assert pred is not None and 0.0 < pred.probability < 1.0


def test_the_hybrid_strategy_gets_no_prediction_and_logs_no_error(caplog):
    from sibyl.trading.hybrid import HybridStrategy

    reg, _ = _registry_with_economics()
    strat = HybridStrategy(registry=reg)
    with caplog.at_level(logging.WARNING):
        assert strat._get_prediction("KXCPI-26OCT-T0.2") is None
    assert not [r for r in caplog.records if "Prediction failed" in r.getMessage()]


def test_the_backtester_takes_no_trade_on_a_refusal():
    """It used to substitute 0.5 on ANY exception, which is a price."""
    from sibyl.domains.economics.backtest import EconomicsBacktester, EconomicsBacktestEvent

    bt = EconomicsBacktester(model=EconomicsPredictionModel(), min_edge_cents=0.0)
    for cid in ("KXCPI-26OCT-T0.2", "KXFEDDECISION-26DEC-H25"):
        ev = EconomicsBacktestEvent(
            contract_id=cid,
            outcome=1,
            event_date=datetime(2026, 10, 1, tzinfo=UTC),
            market_mid_cents=30,
            description="refused",
        )
        assert bt._evaluate_event(ev, {}) is None


# ── fold: the gate keys on every identity the caller hands in ────────────────────
# Verify (fail-open) Latent 1: KXFEDDECISION with metadata.extra={} priced at 0.5,
# because the code gate read only metadata. Latent 2: KXCPI metadata under a
# different contract_id priced at 0.98, because the unit gate read only contract_id.


def _bare_meta(raw_id: str) -> base_mod.ContractMetadata:
    return base_mod.ContractMetadata(
        domain="economics", contract_type="generic", raw_id=raw_id, extra={}
    )


@pytest.mark.parametrize(
    "cid",
    [
        "KXFEDDECISION-26OCT-C25",
        "KXFEDDECISION-26OCT-H25",
        "KXFEDDECISION-26OCT-H0",
        "kxfeddecision-26oct-h0 ",
    ],
)
def test_a_fed_decision_ticker_is_refused_whatever_the_metadata_says(model, cid):
    exc = _assert_no_prediction(lambda: model.predict_full(cid, _bare_meta(cid)))
    assert "fed_decision_code_unverified" in exc.reason


@pytest.mark.parametrize("cid", ["KXCPI-26OCT-T0.2", "KXFEDDECISION-26OCT-H25"])
def test_the_metadata_raw_id_is_gated_even_under_another_contract_id(model, cid):
    meta = _PARSER.parse(cid)
    if cid.startswith("KXCPI"):
        # Unit gate keyed on raw_id; strip the indicator-based Fed route out of the test.
        _assert_no_prediction(lambda: model.predict_full("POLY-0xabc", meta))
    else:
        meta.extra.clear()
        _assert_no_prediction(lambda: model.predict_full("POLY-0xabc", meta))


def test_control_a_gdp_raw_id_under_another_contract_id_still_prices():
    m = _expert_model()
    out = m.predict_full("POLY-0xabc", _PARSER.parse("KXGDP-26OCT30-T2.0"))
    assert 0.0 < out["probability"] < 1.0


def test_control_fedcombo_with_bare_metadata_is_not_caught_by_the_fed_decision_gate():
    m = EconomicsPredictionModel()
    cid = "KXFEDCOMBO-26OCT-1-T0"
    assert m._refusal_reason(cid, _bare_meta(cid)) is None


# ── fold: a refusal is cached, so the context is not rebuilt on every poll ────────
# Verify (collateral) F1: on the fix, 16 refused contracts x 30 polls built the full
# prediction context (FMP HTTP + FRED load) 480 times; the base built it once per
# prediction_cache_seconds because the (wrong) price was cached.


def _counting_registry():
    reg, plugin = _registry_with_economics()
    calls: list[str] = []

    def _ctx(metadata):
        calls.append(metadata.raw_id)
        return {}

    plugin.get_prediction_context = _ctx  # type: ignore[method-assign]
    return reg, calls


def _directional(reg, ttl: int):
    from sibyl.trading.directional import DirectionalConfig, DirectionalStrategy

    return DirectionalStrategy(
        config=DirectionalConfig(use_meta_labeling=False, prediction_cache_seconds=ttl),
        registry=reg,
    )


def _hybrid(reg, ttl: int):
    from sibyl.trading.hybrid import HybridConfig, HybridStrategy

    return HybridStrategy(config=HybridConfig(prediction_cache_seconds=ttl), registry=reg)


@pytest.mark.parametrize("make", [_directional, _hybrid])
def test_a_refusal_builds_the_context_once_per_cache_window(make):
    reg, calls = _counting_registry()
    strat = make(reg, 1800)
    for _ in range(30):
        assert strat._get_prediction("KXCPI-26OCT-T0.2") is None
        assert strat._get_prediction("KXFEDDECISION-26DEC-H25") is None
    assert calls == ["KXCPI-26OCT-T0.2", "KXFEDDECISION-26DEC-H25"]


@pytest.mark.parametrize("make", [_directional, _hybrid])
def test_control_a_refusal_expires_with_the_cache_window(make):
    reg, calls = _counting_registry()
    strat = make(reg, 0)
    for _ in range(3):
        assert strat._get_prediction("KXCPI-26OCT-T0.2") is None
    assert len(calls) == 3


@pytest.mark.parametrize("make", [_directional, _hybrid])
def test_a_context_change_clears_the_cached_refusal(make):
    reg, calls = _counting_registry()
    strat = make(reg, 1800)
    assert strat._get_prediction("KXCPI-26OCT-T0.2") is None
    strat.set_context(season=2026)
    assert strat._get_prediction("KXCPI-26OCT-T0.2") is None
    assert len(calls) == 2


@pytest.mark.parametrize("make", [_directional, _hybrid])
def test_control_a_cached_refusal_does_not_block_a_priced_contract(make):
    reg, calls = _counting_registry()
    strat = make(reg, 1800)
    assert strat._get_prediction("KXCPI-26OCT-T0.2") is None
    pred = strat._get_prediction("KXGDP-26OCT30-T2.0")
    assert pred is not None and 0.0 < pred.probability < 1.0


@pytest.mark.parametrize(
    "cid",
    [
        "KXCPI-26OCT-T0.2",
        # Fold E: the series token is stripped before the unit lookup.
        " KXCPI-26OCT-T0.2",
        "KXFEDDECISION-26OCT-H25",
    ],
)
def test_the_contract_id_is_gated_even_when_the_raw_id_is_another_venue(model, cid):
    """The mirror of the raw_id case: the contract_id alone is enough to refuse."""
    meta = _bare_meta("POLY-0xabc")
    if cid.strip().startswith("KXCPI"):
        meta.extra.update(_PARSER.parse(cid.strip()).extra)
    _assert_no_prediction(lambda: model.predict_full(cid, meta))


# ── fold r1 ─────────────────────────────────────────────────────────────────────


def test_the_fed_decision_indicator_alone_refuses_under_foreign_ids(model):
    """Fold D: neither id is a KXFEDDECISION ticker; the parsed indicator still refuses."""
    parsed = _PARSER.parse("KXFEDDECISION-26OCT-H25")
    meta = base_mod.ContractMetadata(
        domain="economics",
        contract_type=parsed.contract_type,
        raw_id="POLY-0xdef",
        extra=dict(parsed.extra),
    )
    assert meta.extra["indicator"] == "FED_DECISION"
    exc = _assert_no_prediction(lambda: model.predict_full("POLY-0xabc", meta))
    assert "fed_decision_code_unverified" in exc.reason


def test_control_fed_combo_extra_under_foreign_ids_is_not_caught_by_the_fed_gate():
    parsed = _PARSER.parse("KXFEDCOMBO-26OCT-1-T0")
    meta = base_mod.ContractMetadata(
        domain="economics",
        contract_type=parsed.contract_type,
        raw_id="POLY-0xdef",
        extra=dict(parsed.extra),
    )
    assert meta.extra["indicator"] == "FED_COMBO"
    assert EconomicsPredictionModel()._refusal_reason("POLY-0xabc", meta) is None


class _Clock:
    """A settable ``datetime`` for the strategy modules (``datetime.now`` only)."""

    now_value = datetime(2026, 10, 18, 12, 0, 0, tzinfo=UTC)

    @classmethod
    def install(cls, monkeypatch, module) -> type[datetime]:
        clock = cls

        class _Frozen(datetime):
            @classmethod
            def now(cls, tz=None):  # type: ignore[override]
                return clock.now_value

        monkeypatch.setattr(module, "datetime", _Frozen)
        return _Frozen


@pytest.mark.parametrize("make", [_directional, _hybrid])
def test_a_refusal_is_cached_until_exactly_the_window_and_not_at_it(make, monkeypatch):
    """Fold C: cached at refused_at + N - 1us (0 builds), re-predicted at + N (1 build).

    ``<`` matches the price cache's own comparator.
    """
    from datetime import timedelta

    import sibyl.trading.directional as directional_mod
    import sibyl.trading.hybrid as hybrid_mod

    for mod in (directional_mod, hybrid_mod):
        _Clock.install(monkeypatch, mod)
    t0 = datetime(2026, 10, 18, 12, 0, 0, tzinfo=UTC)
    ttl = 1800
    reg, calls = _counting_registry()
    strat = make(reg, ttl)
    cid = "KXCPI-26OCT-T0.2"

    monkeypatch.setattr(_Clock, "now_value", t0)
    assert strat._get_prediction(cid) is None
    assert len(calls) == 1

    monkeypatch.setattr(_Clock, "now_value", t0 + timedelta(seconds=ttl, microseconds=-1))
    assert strat._get_prediction(cid) is None
    assert len(calls) == 1, "the refusal must still be cached one microsecond before N"

    monkeypatch.setattr(_Clock, "now_value", t0 + timedelta(seconds=ttl))
    assert strat._get_prediction(cid) is None
    assert len(calls) == 2, "the refusal must expire at exactly N"
