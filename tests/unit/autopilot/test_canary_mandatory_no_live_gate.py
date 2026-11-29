"""Under ``live_gate_mode = "mandatory"``, no live verdict means no promote — for
EVERY domain (operator decision 2026-09-24, option A).

The hole this closes: a domain configured ``mandatory`` but outside
``LIVE_GATE_DOMAINS`` (weather: it inherits ``[defaults] live_gate_mode =
"mandatory"``) promoted shadow → production on the canary metric alone.
``_compute_live_confirmation`` returned ``None`` for it, ``live_gate_outcome``
treats ``None`` as a no-op, and the mandatory fail-closed guard covered only
``LIVE_GATE_DOMAINS``. Two siblings of the same class — an empty production
slot filled with no comparison and no live verdict — sat in ``canary_check``
and ``run_once``.

These drive ``canary_check`` (what ``sibyl-autopilot-canary.timer`` runs, via
``sibyl autopilot canary --all``) and ``run_once`` (``sibyl autopilot retrain
--all``), not the helpers alone. Each non-control test fails on the pre-fix code.

SINCE RSI S2' (2026-09-26) weather IS live-gated, and its writes into a tier the book
does not serve are held by the weather serving interlock (production, since RSI S3). No real domain is "served from the
registry, with no live gate" any more, but the guard this file pins still stands for
the next one. So weather STANDS IN for that domain here: the autouse fixture below
removes it from ``LIVE_GATE_DOMAINS`` and declares its book serves the registry, for
this module only.
"""

from __future__ import annotations

import json
import logging
import subprocess
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

import sibyl.autopilot.live_confirmation as lc_mod
from sibyl.autopilot.live_confirmation import (
    DEFERRED_DOMAIN,
    INSUFFICIENT,
    PASS_NON_INFERIORITY,
    LiveConfirmation,
    deferred_domain_confirmation,
    live_gate_outcome,
)
from sibyl.autopilot.retrain_loop import (
    _VALID_DOMAINS,
    AutopilotConfig,
    _compute_live_confirmation,
    canary_check,
    run_once,
)
from sibyl.models.registry import ModelEntry, ModelRegistry

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _weather_stands_in_for_an_ungated_served_domain(monkeypatch: pytest.MonkeyPatch) -> None:
    """See the module docstring. Every reader of ``LIVE_GATE_DOMAINS`` reads the
    module attribute at call time, so patching it reaches them all."""
    from sibyl.domains.weather import serving

    monkeypatch.setattr(lc_mod, "LIVE_GATE_DOMAINS", lc_mod.LIVE_GATE_DOMAINS - {"weather"})
    # A domain served from EVERY registry tier: weather itself serves paper_active only.
    monkeypatch.setattr(serving, "SERVED_TIERS", frozenset({"paper_active", "production"}))


@pytest.fixture
def registry(tmp_path: Path) -> ModelRegistry:
    return ModelRegistry(path=tmp_path / "registry.json", backend="json")


@pytest.fixture(autouse=True)
def _admit_offline_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    """run_once runs the crypto offline gate before any promotion; these tests
    exercise the promotion decision, so admit (as test_retrain_loop.py does)."""
    from sibyl.domains.crypto.offline_gate import OfflineGateVerdict

    monkeypatch.setattr(
        "sibyl.autopilot.retrain_loop.evaluate_crypto_offline_gate",
        lambda model_dir: OfflineGateVerdict(True, "test:admit", 4, 0.05, 0.03),
    )


@pytest.fixture(autouse=True)
def _audit_writes_stay_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Path]:
    """No test here may write the REAL audit trail (#2328: the relative default
    ``data/audit_trail.jsonl`` put test decisions into production's trail).
    Every canary_check / run_once call passes ``_cfg(tmp_path, ...)``; this makes
    that a checked invariant rather than a convention — any audit write that
    lands outside ``tmp_path`` fails the test that made it."""
    import sibyl.autopilot.retrain_loop as rl

    real = rl._append_audit
    written: list[Path] = []

    def guarded(path, event):  # noqa: ANN001, ANN202
        p = Path(path).resolve()
        assert tmp_path.resolve() in p.parents, f"audit write outside tmp_path: {p}"
        written.append(p)
        return real(path, event)

    monkeypatch.setattr(rl, "_append_audit", guarded)
    return written


def test_the_audit_guard_fires_on_a_write_outside_tmp() -> None:
    """The guard is live, not decorative: a default-config write trips it."""
    import sibyl.autopilot.retrain_loop as rl

    with pytest.raises(AssertionError, match="audit write outside tmp_path"):
        rl._append_audit(rl._DEFAULT_AUDIT_PATH, {"event": "must_not_land"})


def _entry(
    model_id: str, domain: str, version: int, root: Path, *, status: str, age_weeks: float = 0.0
) -> ModelEntry:
    ts = (datetime.now(UTC) - timedelta(weeks=age_weeks)).isoformat()
    path = root / model_id
    path.mkdir(parents=True, exist_ok=True)
    return ModelEntry(
        model_id=model_id,
        domain=domain,
        version=version,
        path=str(path),
        status=status,
        trained_at=ts,
        registered_at=ts,
        n_features=10,
        metrics={},
    )


class _Spy:
    """Records every registry.promote call while still performing it."""

    def __init__(self, registry: ModelRegistry) -> None:
        self.calls: list[tuple[str, str]] = []
        real = registry.promote

        def promote(model_id: str, to_status: str = "production", *a, **kw):  # noqa: ANN002, ANN003
            self.calls.append((model_id, to_status))
            return real(model_id, to_status, *a, **kw)

        registry.promote = promote  # type: ignore[method-assign]

    def to(self, status: str) -> list[str]:
        return [m for m, s in self.calls if s == status]


def _cfg(tmp_path: Path, mode: str) -> AutopilotConfig:
    return AutopilotConfig(
        min_shadow_weeks=3,
        canary_metric="ic",
        audit_path=str(tmp_path / "audit.jsonl"),
        live_gate_mode=mode,
    )


def _split_cfg(tmp_path: Path, *, default: str, domain: str, mode: str) -> AutopilotConfig:
    """A config whose DEFAULT mode and one DOMAIN's override disagree — the
    shape of gmk's real configs/autopilot.toml ([defaults] mandatory; crypto,
    economics, mlb, nfl, nhl overridden to advisory)."""
    cfg = _cfg(tmp_path, default)
    cfg.domains[domain] = replace(cfg.for_domain(domain), live_gate_mode=mode)
    return cfg


def _last_audit(tmp_path: Path) -> dict:
    """The newest record in the test's audit trail — the firing oracle."""
    lines = (tmp_path / "audit.jsonl").read_text().splitlines()
    return json.loads(lines[-1])


def _beats(shadow_id: str):  # noqa: ANN202
    """Canary metric lookup where the shadow beats production (Layer 0 passes)."""
    return lambda domain, model_id, metric: 0.12 if model_id == shadow_id else 0.10


class _RecordingLiveFn:
    """A live_confirmation_fn that would PASS — and records whether it ran."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, **kw) -> LiveConfirmation:  # noqa: ANN003
        self.calls += 1
        return LiveConfirmation(
            domain=kw["domain"],
            challenger_id=kw["challenger_id"],
            challenger_version=kw["challenger_version"],
            incumbent_id=None,
            incumbent_version=None,
            metric_kind="rank_ic",
            verdict=PASS_NON_INFERIORITY,
            stage="non_inferiority",
            passed=True,
            pre_registered=True,
            n_matched=20,
            n_dropped_universe_mismatch=0,
            mismatch_frac=0.0,
            mean_delta=0.01,
            delta_ci_low=0.001,
            delta_ci_high=0.02,
            low_sample=False,
            min_n=12,
            superiority_n=26,
            reason="stub pass",
        )


def _weather_with_prod_and(registry: ModelRegistry, root: Path, *, tier: str) -> None:
    registry.register(_entry("weather_v2", "weather", 2, root, status="production"))
    registry.register(_entry("weather_v3", "weather", 3, root, status=tier, age_weeks=5))


# ---------------------------------------------------------------------------
# (1) the hole: a non-gated domain under mandatory
# ---------------------------------------------------------------------------


def test_weather_is_not_live_gated() -> None:
    """The premise every test below rests on (in this module: see the autouse fixture)."""
    assert "weather" not in lc_mod.LIVE_GATE_DOMAINS


def test_weather_mandatory_canary_winner_holds_without_a_live_gate(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    _weather_with_prod_and(registry, tmp_path, tier="shadow_production")
    spy = _Spy(registry)
    live_fn = _RecordingLiveFn()

    result = canary_check(
        "weather",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats("weather_v3"),
        live_confirmation_fn=live_fn,
    )

    assert result["decision"] == "hold", result
    assert spy.to("production") == [] and spy.to("paper_active") == []
    assert registry.get_production("weather").model_id == "weather_v2"
    # The HOLD says WHY: the domain has no live gate — not "no pre-registration".
    assert "LIVE-GATE BLOCK (mandatory)" in result["reason"]
    assert "no live gate" in result["reason"]
    assert result["live_confirmation"]["verdict"] == DEFERRED_DOMAIN
    assert result["live_confirmation"]["passed"] is False
    assert result["live_gate_mode"] == "mandatory"
    # The verdict names the challenger the canary actually evaluated (#2329 r2),
    # and the domain it evaluated it for (#2329 r3, Gemini).
    assert result["live_confirmation"]["challenger_id"] == "weather_v3"
    assert result["live_confirmation"]["challenger_version"] == 3
    assert result["live_confirmation"]["domain"] == "weather"
    # The BLOCK annotation carries the verdict's OWN reason (#2329 r3, GLM): a fixed
    # string would hold every domain for the same unexplained cause.
    assert result["reason"].endswith(
        f"; LIVE-GATE BLOCK (mandatory): {result['live_confirmation']['reason']}"
    )
    # A non-gated domain's verdict is the deferral itself; the injected live
    # function (a would-PASS stub) is never consulted for it.
    assert live_fn.calls == 0


def test_control_weather_advisory_still_promotes_on_the_canary(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """CONTROL (passes before and after): advisory never blocks."""
    _weather_with_prod_and(registry, tmp_path, tier="shadow_production")
    spy = _Spy(registry)

    result = canary_check(
        "weather",
        _cfg(tmp_path, "advisory"),
        registry,
        metric_lookup=_beats("weather_v3"),
    )

    assert result["decision"] == "promoted", result
    assert spy.to("production") == ["weather_v3"]
    assert registry.get_production("weather").model_id == "weather_v3"


def test_control_weather_mandatory_canary_loser_still_holds(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """CONTROL: a shadow that loses the canary holds in either version."""
    _weather_with_prod_and(registry, tmp_path, tier="shadow_production")
    result = canary_check(
        "weather",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=lambda d, m, c: 0.05 if m == "weather_v3" else 0.10,
    )
    assert result["decision"] == "hold"
    assert registry.get_production("weather").model_id == "weather_v2"


@pytest.mark.parametrize("mode", ["mandatory", "advisory"])
def test_the_non_gated_verdict_is_a_deferral_never_none(
    registry: ModelRegistry, tmp_path: Path, mode: str
) -> None:
    """``None`` now means only "a gated domain's verdict could not be computed"."""
    entry = _entry("weather_v3", "weather", 3, tmp_path, status="shadow_production")
    cfg = _cfg(tmp_path, mode)
    for domain in ("weather", "WEATHER"):
        lc = _compute_live_confirmation(
            registry, None, domain, entry, cfg.for_domain("weather"), _RecordingLiveFn()
        )
        assert lc is not None
        assert lc.verdict == DEFERRED_DOMAIN and lc.passed is False
        assert lc.domain == "weather"
        assert (lc.challenger_id, lc.challenger_version) == ("weather_v3", 3)
        assert "no live gate" in lc.reason


# ---------------------------------------------------------------------------
# (3) keep pinned: a GATED domain whose verdict cannot be computed
# ---------------------------------------------------------------------------


def test_equities_mandatory_with_no_computable_verdict_holds(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    registry.register(_entry("eq_v7", "equities", 7, tmp_path, status="production"))
    registry.register(
        _entry("eq_v8", "equities", 8, tmp_path, status="shadow_production", age_weeks=5)
    )
    result = canary_check(
        "equities",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats("eq_v8"),
        live_confirmation_fn=lambda **kw: None,
    )
    assert result["decision"] == "hold"
    assert "could not be computed" in result["reason"]
    assert registry.get_production("equities").model_id == "eq_v7"


# ---------------------------------------------------------------------------
# (4) the paper_active / precomputed_lc path cannot advance a non-gated domain
# ---------------------------------------------------------------------------


def test_weather_paper_active_does_not_graduate_under_mandatory(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """A paper_active weather model (placed by hand — nothing automatic puts it
    there) must not graduate on the canary alone; and DEFERRED is insufficient_*,
    so it is not demoted either (a data gap is not degradation evidence)."""
    _weather_with_prod_and(registry, tmp_path, tier="paper_active")
    spy = _Spy(registry)

    result = canary_check(
        "weather",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats("weather_v3"),
    )

    assert result["decision"] == "hold", result
    assert result["source_tier"] == "paper_active"
    assert spy.calls == []
    assert registry.get("weather_v3").status == "paper_active"
    assert registry.get_production("weather").model_id == "weather_v2"


def test_weather_shadow_never_takes_edge_a_even_on_a_would_pass_stub(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """Edge A (shadow → paper_active) needs a PASSING verdict; a non-gated domain
    has none, whatever an injected function would have said."""
    _weather_with_prod_and(registry, tmp_path, tier="shadow_production")
    spy = _Spy(registry)
    result = canary_check(
        "weather",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats("weather_v3"),
        live_confirmation_fn=_RecordingLiveFn(),
    )
    assert result["decision"] == "hold"
    assert spy.to("paper_active") == [] and spy.to("production") == []


# ---------------------------------------------------------------------------
# H2 — canary_check: an EMPTY production slot under mandatory
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("domain", ["weather", "equities"])
def test_mandatory_empty_production_slot_holds_in_the_canary(
    registry: ModelRegistry, tmp_path: Path, domain: str
) -> None:
    """Gated or not: an empty slot is filled by an operator, not by the canary
    with no comparison and no live verdict."""
    registry.register(
        _entry(f"{domain}_v3", domain, 3, tmp_path, status="shadow_production", age_weeks=5)
    )
    spy = _Spy(registry)

    result = canary_check(
        domain, _cfg(tmp_path, "mandatory"), registry, metric_lookup=lambda d, m, c: 0.12
    )

    assert result["decision"] == "hold", result
    assert spy.calls == []
    assert registry.get_production(domain) is None
    assert "no production model" in result["reason"]
    assert f"sibyl model promote {domain}_v3" in result["reason"]


def test_control_advisory_empty_production_slot_is_still_filled_by_the_canary(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """CONTROL (passes before and after): advisory keeps the bootstrap fill."""
    registry.register(_entry("mlb_v3", "mlb", 3, tmp_path, status="shadow_production", age_weeks=5))
    result = canary_check(
        "mlb", _cfg(tmp_path, "advisory"), registry, metric_lookup=lambda d, m, c: 0.12
    )
    assert result["decision"] == "promoted"
    assert registry.get_production("mlb").model_id == "mlb_v3"


def test_advisory_bootstrap_fill_in_the_canary_is_logged_as_a_warning(
    registry: ModelRegistry, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    registry.register(_entry("mlb_v3", "mlb", 3, tmp_path, status="shadow_production", age_weeks=5))
    with caplog.at_level(logging.WARNING, logger="sibyl.autopilot.retrain_loop"):
        canary_check(
            "mlb", _cfg(tmp_path, "advisory"), registry, metric_lookup=lambda d, m, c: 0.12
        )
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("no comparison and no live verdict" in r.getMessage() for r in warned), warned


# ---------------------------------------------------------------------------
# H3 — run_once: an EMPTY production slot under mandatory
# ---------------------------------------------------------------------------


def _trainer(registry: ModelRegistry, root: Path, model_id: str, domain: str):  # noqa: ANN202
    def run(cmd, **kwargs):  # noqa: ANN001, ANN003
        registry.register(_entry(model_id, domain, 99, root, status="experimental"))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=f"{model_id} trained")

    return run


@pytest.mark.parametrize("domain", ["weather", "equities"])
def test_mandatory_empty_production_slot_holds_in_run_once(
    registry: ModelRegistry, tmp_path: Path, domain: str
) -> None:
    spy = _Spy(registry)
    outcome = run_once(
        domain,
        _cfg(tmp_path, "mandatory"),
        registry,
        train_runner=_trainer(registry, tmp_path, f"{domain}_v99", domain),
        backtest_runner=lambda *_: {"ic": 0.1, "sharpe": 1.0, "hit_rate": 0.55},
    )
    assert outcome.decision == "no_production_held", outcome
    assert spy.calls == []
    assert registry.get_production(domain) is None
    assert f"sibyl model promote {domain}_v99" in outcome.reason


def test_control_advisory_run_once_still_fills_an_empty_production_slot(
    registry: ModelRegistry, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """CONTROL: advisory keeps today's direct registration (and now warns)."""
    with caplog.at_level(logging.WARNING, logger="sibyl.autopilot.retrain_loop"):
        outcome = run_once(
            "crypto",
            _cfg(tmp_path, "advisory"),
            registry,
            train_runner=_trainer(registry, tmp_path, "crypto_v99", "crypto"),
            backtest_runner=lambda *_: {"ic": 0.1, "sharpe": 1.0, "hit_rate": 0.55},
        )
    assert outcome.decision == "no_production"
    assert registry.get_production("crypto").model_id == "crypto_v99"


def test_advisory_run_once_bootstrap_fill_is_logged_as_a_warning(
    registry: ModelRegistry, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="sibyl.autopilot.retrain_loop"):
        run_once(
            "crypto",
            _cfg(tmp_path, "advisory"),
            registry,
            train_runner=_trainer(registry, tmp_path, "crypto_v99", "crypto"),
            backtest_runner=lambda *_: {"ic": 0.1, "sharpe": 1.0, "hit_rate": 0.55},
        )
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("no comparison and no live verdict" in r.getMessage() for r in warned), warned


# ---------------------------------------------------------------------------
# #2329 round 1 — pins for the new guards
# ---------------------------------------------------------------------------


def test_the_deferral_reason_is_pinned_in_full() -> None:
    lc = deferred_domain_confirmation(domain="Weather", challenger_id="w3", challenger_version=3)
    assert lc.reason == (
        "INSUFFICIENT: domain 'weather' has no live gate — no live-settled paired "
        "comparison exists to confirm a promotion (live-gated domains: crypto, "
        "economics, equities, mlb, nfl, nhl)"
    )


@pytest.mark.parametrize(
    ("default", "domain", "mode", "decision"),
    [
        ("mandatory", "mlb", "advisory", "promoted"),  # gmk's shape: mlb's advisory slot fills
        ("advisory", "weather", "mandatory", "hold"),  # the reverse
    ],
)
def test_h2_reads_the_domain_mode_not_the_default(
    registry: ModelRegistry, tmp_path: Path, default: str, domain: str, mode: str, decision: str
) -> None:
    registry.register(
        _entry(f"{domain}_v3", domain, 3, tmp_path, status="shadow_production", age_weeks=5)
    )
    result = canary_check(
        domain,
        _split_cfg(tmp_path, default=default, domain=domain, mode=mode),
        registry,
        metric_lookup=lambda d, m, c: 0.12,
    )
    assert result["decision"] == decision, result
    assert (registry.get_production(domain) is None) == (decision == "hold")


@pytest.mark.parametrize(
    ("default", "domain", "mode", "decision"),
    [
        ("mandatory", "crypto", "advisory", "no_production"),
        ("advisory", "weather", "mandatory", "no_production_held"),
    ],
)
def test_h3_reads_the_domain_mode_not_the_default(
    registry: ModelRegistry, tmp_path: Path, default: str, domain: str, mode: str, decision: str
) -> None:
    outcome = run_once(
        domain,
        _split_cfg(tmp_path, default=default, domain=domain, mode=mode),
        registry,
        train_runner=_trainer(registry, tmp_path, f"{domain}_v99", domain),
        backtest_runner=lambda *_: {"ic": 0.1, "sharpe": 1.0, "hit_rate": 0.55},
    )
    assert outcome.decision == decision, outcome


def test_mandatory_empty_slot_holds_a_paper_active_source_too(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    """The empty-slot hold is about the SLOT, whatever tier the source is in."""
    registry.register(
        _entry("weather_v3", "weather", 3, tmp_path, status="paper_active", age_weeks=5)
    )
    spy = _Spy(registry)
    result = canary_check(
        "weather", _cfg(tmp_path, "mandatory"), registry, metric_lookup=lambda d, m, c: 0.12
    )
    assert result["decision"] == "hold" and result["source_tier"] == "paper_active"
    assert spy.calls == [] and registry.get_production("weather") is None


def test_the_h2_hold_is_recorded_in_the_audit_trail(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    registry.register(
        _entry("weather_v3", "weather", 3, tmp_path, status="shadow_production", age_weeks=5)
    )
    result = canary_check(
        "weather", _cfg(tmp_path, "mandatory"), registry, metric_lookup=lambda d, m, c: 0.12
    )
    rec = _last_audit(tmp_path)
    assert rec["event"] == "autopilot_canary" and rec["decision"] == "hold"
    # The COMPLETE reason: a substring pin let a corrupted command (`… --bogus`) pass.
    # Pinned on the RETURNED result as well as the audit row (#2329 r3, DeepSeek): the
    # caller acts on the result, and the two must not diverge.
    h2 = (
        "shadow_production weather_v3 aged 5.0wk, but weather has no production model "
        "and live_gate_mode is mandatory: an empty slot is not filled with no comparison "
        "and no live verdict — operator bootstrap: `sibyl model promote weather_v3`"
    )
    assert rec["reason"] == h2
    assert result["reason"] == h2


def test_the_h3_hold_is_recorded_and_leaves_the_candidate_registered(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    outcome = run_once(
        "weather",
        _cfg(tmp_path, "mandatory"),
        registry,
        train_runner=_trainer(registry, tmp_path, "weather_v99", "weather"),
        backtest_runner=lambda *_: {"ic": 0.1, "sharpe": 1.0, "hit_rate": 0.55},
    )
    assert outcome.decision == "no_production_held"
    # The bootstrap command names this id — it must exist to be promoted.
    assert registry.get("weather_v99") is not None
    rec = _last_audit(tmp_path)
    assert rec["event"] == "autopilot_retrain" and rec["decision"] == "no_production_held"
    assert (
        rec["reason"]
        == outcome.reason
        == (
            "No existing production model for weather and live_gate_mode is mandatory: "
            "weather_v99 is NOT registered as production (no comparison, no live verdict) — "
            "operator bootstrap: `sibyl model promote weather_v99`"
        )
    )


# ---------------------------------------------------------------------------
# #2329 round 3 — the BLOCK annotation carries the verdict's own reason
# ---------------------------------------------------------------------------


def _not_passed(domain: str, challenger: str = "eq_v8", version: int = 8) -> LiveConfirmation:
    """A gated domain's verdict that did not pass: INSUFFICIENT, a data gap. For a SHADOW
    source it reaches live_gate_outcome's mandatory block, and so would a FAIL. The
    only early return on a failing verdict is the paper_active DEMOTION, which needs a
    paper_active model and an explicit fail_* verdict. (Edge A, shadow → paper_active,
    needs a PASSING verdict.)"""
    return LiveConfirmation(
        domain=domain,
        challenger_id=challenger,
        challenger_version=version,
        incumbent_id="eq_v7",
        incumbent_version=7,
        metric_kind="rank_ic",
        verdict=INSUFFICIENT,
        stage="non_inferiority",
        passed=False,
        pre_registered=True,
        n_matched=4,
        n_dropped_universe_mismatch=0,
        mismatch_frac=0.0,
        mean_delta=0.0,
        delta_ci_low=None,
        delta_ci_high=None,
        low_sample=True,
        min_n=12,
        superiority_n=26,
        reason="only 4 matched units; the live gate needs 12",
    )


@pytest.mark.parametrize(
    "lc",
    [
        deferred_domain_confirmation(domain="weather", challenger_id="w3", challenger_version=3),
        _not_passed("equities"),
    ],
    ids=["deferred-weather", "gated-equities"],
)
def test_the_mandatory_block_annotation_carries_the_verdicts_reason(lc: LiveConfirmation) -> None:
    """GLM (#2329 r3): a fixed annotation passed every existing test, for weather and
    gated domains alike. The annotation IS the reason a hold gives the operator."""
    promote, annotation = live_gate_outcome(True, lc, "mandatory")
    assert promote is False
    assert annotation == f"LIVE-GATE BLOCK (mandatory): {lc.reason}"


def test_a_gated_canary_hold_says_the_verdicts_reason(
    registry: ModelRegistry, tmp_path: Path
) -> None:
    registry.register(_entry("eq_v7", "equities", 7, tmp_path, status="production"))
    registry.register(
        _entry("eq_v8", "equities", 8, tmp_path, status="shadow_production", age_weeks=5)
    )
    lc = _not_passed("equities")
    result = canary_check(
        "equities",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats("eq_v8"),
        live_confirmation_fn=lambda **kw: lc,
    )
    assert result["decision"] == "hold", result
    # WHOLE, not a suffix (#2329 canary-pins r1, DeepSeek): the Layer-0 half is the
    # operator's evidence that the shadow won the canary, and it has to be right too.
    assert result["reason"] == (
        "shadow_production eq_v8 beats production on ic (0.1200 > 0.1000) after 5.0wk soak; "
        f"LIVE-GATE BLOCK (mandatory): {lc.reason}"
    )
    assert result["live_confirmation"]["domain"] == "equities"


@pytest.mark.parametrize(
    "lc",
    [
        deferred_domain_confirmation(domain="weather", challenger_id="w3", challenger_version=3),
        _not_passed("equities"),
    ],
    ids=["deferred-weather", "gated-equities"],
)
def test_the_mandatory_moot_annotation_carries_the_verdicts_reason(lc: LiveConfirmation) -> None:
    """The BLOCK annotation's sibling (canary-pins r1: Gemini, GLM, Kimi each found a
    survivor here). A shadow that lost the canary is not promoted whatever the live
    gate says, and the annotation must still carry the verdict's own reason."""
    assert live_gate_outcome(False, lc, "mandatory") == (
        False,
        f"live-gate moot (Layer 0 rejected): {lc.reason}",
    )


def test_the_pass_and_advisory_annotations_carry_the_verdicts_reason() -> None:
    """The last two annotation branches, whole (canary-pins r1: Grok, Kimi named them
    as unpinned beside the moot branch)."""
    lc = _not_passed("equities")
    passed = replace(
        lc, passed=True, verdict=PASS_NON_INFERIORITY, reason="non-inferior on 30 units"
    )
    assert live_gate_outcome(True, passed, "mandatory") == (
        True,
        "live-gate PASS (mandatory): non-inferior on 30 units",
    )
    assert live_gate_outcome(True, lc, "advisory") == (
        True,
        f"live-gate (advisory, non-binding): {lc.reason}",
    )


def test_the_advisory_annotation_for_a_canary_loser_is_whole() -> None:
    """The advisory arm with base_promote=False (canary-pins r2: Gemini, Grok, Kimi).
    Only its True half was pinned, so "advisory and Layer 0 rejected" could return
    anything. Advisory never changes base_promote, and the annotation is the same."""
    lc = _not_passed("equities")
    assert live_gate_outcome(False, lc, "advisory") == (
        False,
        f"live-gate (advisory, non-binding): {lc.reason}",
    )


def test_a_canary_loser_hold_says_the_whole_reason(registry: ModelRegistry, tmp_path: Path) -> None:
    _weather_with_prod_and(registry, tmp_path, tier="shadow_production")
    result = canary_check(
        "weather",
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=lambda d, m, c: 0.05 if m == "weather_v3" else 0.10,
    )
    assert result["decision"] == "hold", result
    assert result["reason"] == (
        "shadow_production weather_v3 does not beat production on ic (0.0500 <= 0.1000); "
        f"live-gate moot (Layer 0 rejected): {result['live_confirmation']['reason']}"
    )


#: An independent literal, not list(_VALID_DOMAINS) (canary-pins r2, OpenAI): a
#: parametrization over the production tuple loses a dropped domain's case silently.
_CANARY_DOMAINS = ("nfl", "crypto", "economics", "mlb", "nhl", "weather", "equities")


def test_the_literal_domain_list_is_the_canarys() -> None:
    """Dropping or adding a domain fails HERE, so the per-domain pin below can't
    shrink with it. Order is not the contract."""
    assert sorted(_CANARY_DOMAINS) == sorted(_VALID_DOMAINS)


@pytest.mark.parametrize("domain", _CANARY_DOMAINS)
def test_the_live_confirmation_names_every_domain_the_canary_checks(
    registry: ModelRegistry, tmp_path: Path, domain: str
) -> None:
    """Over EVERY domain canary_check handles (canary-pins r1, OpenAI): a result that
    reported "weather" or "equities" whatever the domain passed the two-domain pin.
    The gated domains' stub echoes the domain it is handed, so this also pins that the
    canary asks the live gate about the right domain."""
    registry.register(_entry(f"{domain}_v2", domain, 2, tmp_path, status="production"))
    registry.register(
        _entry(f"{domain}_v3", domain, 3, tmp_path, status="shadow_production", age_weeks=5)
    )
    result = canary_check(
        domain,
        _cfg(tmp_path, "mandatory"),
        registry,
        metric_lookup=_beats(f"{domain}_v3"),
        live_confirmation_fn=lambda **kw: _not_passed(kw["domain"], f"{domain}_v3", 3),
    )
    assert result["decision"] == "hold", result
    assert result["live_confirmation"]["domain"] == domain
