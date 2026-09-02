"""The ADR-016 conjunctive posterior floor in Tournament.is_auto_promotable.

Verifies the gate is (a) byte-identical to the point check when the flag is OFF,
(b) an additional confidence requirement when ON (can only reject, never relax),
(c) fail-soft (cold/errored posterior defers to the point check), and (d) still
hard-capped at shadow_production (live is unreachable — ADR-005 asymmetry).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from sibyl.research.tournament import (
    ChallengerSpec,
    LeaderboardEntry,
    RoundResult,
    Tournament,
)


def _passing_entry(name: str = "chal") -> LeaderboardEntry:
    """A leaderboard entry that clears every point check (mean_ic/streak/DSR/
    pred_std) so the posterior floor is the only thing that can reject it."""
    return LeaderboardEntry(
        challenger_name=name,
        n_rounds=8,
        mean_ic=0.25,
        std_ic=0.05,
        ic_ir=5.0,
        deflated_sharpe=0.7,
        last_ic=0.25,
        consecutive_lead_rounds=5,
        eligible_for_shadow_soak=True,
        last_updated="2026-06-01T00:00:00Z",
        pred_std=0.10,
    )


def _tournament(tmp_path: Path, name: str, ic: float, n_rounds: int) -> Tournament:
    # Explicit bar, pinned to what this suite implicitly used before the base
    # class stopped defaulting to 0.139. These cases are CALIBRATED around it
    # (ic=0.16 is "weak but passes the point check" only against 0.139+0.01),
    # so it is kept as a synthetic fixture threshold — it is not a claim about
    # equities_v7, whose corrected gate bar is 0.0563 (ADR-028).
    t = Tournament(domain="equities", state_path=tmp_path / "t.json", baseline_ic=0.139)
    t.register_challenger(ChallengerSpec(name=name))
    for d in range(1, n_rounds + 1):
        t.record_round(
            RoundResult(
                challenger_name=name,
                round_at=f"2026-{d:02d}-01T00:00:00Z",
                ic=ic,
                n_observations=200,
                n_tickers=50,
                pred_std=0.10,
            )
        )
    return t


def test_flag_off_ignores_posterior(tmp_path, monkeypatch):
    """Flag OFF → the weak posterior is never consulted; the passing entry passes."""
    monkeypatch.delenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", raising=False)
    t = _tournament(tmp_path, "chal", ic=0.16, n_rounds=8)  # weak rounds
    ok, reason = t.is_auto_promotable(_passing_entry(), n_active=1)
    assert ok is True
    assert reason == "auto:strict_gates"


def test_flag_on_warm_weak_posterior_rejects(tmp_path, monkeypatch):
    """Flag ON + a warm low-confidence posterior rejects a point-check-passing entry."""
    monkeypatch.setenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", "1")
    t = _tournament(tmp_path, "chal", ic=0.16, n_rounds=8)  # μ≈bar → low P(IC>bar)
    ok, reason = t.is_auto_promotable(_passing_entry(), n_active=1)
    assert ok is False
    assert "posterior_confidence" in reason


def test_flag_on_warm_strong_posterior_passes(tmp_path, monkeypatch):
    """Flag ON + a warm high-confidence posterior passes."""
    monkeypatch.setenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", "1")
    t = _tournament(tmp_path, "chal", ic=0.35, n_rounds=8)  # well above bar
    ok, reason = t.is_auto_promotable(_passing_entry(), n_active=1)
    assert ok is True
    assert reason == "auto:strict_gates"


def test_flag_on_cold_posterior_defers(tmp_path, monkeypatch):
    """Flag ON but < MIN_POSTERIOR_ROUNDS rounds → defer to the point check."""
    monkeypatch.setenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", "1")
    t = _tournament(tmp_path, "chal", ic=0.16, n_rounds=1)  # cold
    ok, reason = t.is_auto_promotable(_passing_entry(), n_active=1)
    assert ok is True  # cold posterior never rejects


def test_flag_on_posterior_error_defers(tmp_path, monkeypatch):
    """A posterior fault must never move the gate — defer to the point check."""
    monkeypatch.setenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", "1")
    import sibyl.research.tournament_posteriors as tp

    def _boom(*a, **k):
        raise RuntimeError("posterior exploded")

    monkeypatch.setattr(tp, "posterior_confidence", _boom)
    t = _tournament(tmp_path, "chal", ic=0.16, n_rounds=8)  # would reject if it ran
    ok, reason = t.is_auto_promotable(_passing_entry(), n_active=1)
    assert ok is True  # error → defer to (passing) point check


def test_auto_promote_never_reaches_live(tmp_path, monkeypatch):
    """The autonomous path is hard-capped at shadow_production (ADR-005)."""
    monkeypatch.delenv("SIBYL_TOURNAMENT_POSTERIOR_GATE", raising=False)
    t = _tournament(tmp_path, "chal", ic=0.35, n_rounds=8)

    class _RecordingRegistry:
        def __init__(self):
            self.promotions: list[tuple] = []

        def get(self, _model_id):
            # ADR-021 §0: the challenger artifact is registered (non-shadow) so
            # the artifact-registration guard passes and promotion proceeds.
            return SimpleNamespace(status="experimental")

        def promote(self, model_id, to_status):
            self.promotions.append((model_id, to_status))

    reg = _RecordingRegistry()
    decisions = t.auto_promote_eligible([_passing_entry()], reg)

    assert any(d.promoted for d in decisions)
    assert reg.promotions, "expected at least one promotion"
    assert all(status == "shadow_production" for _, status in reg.promotions)
