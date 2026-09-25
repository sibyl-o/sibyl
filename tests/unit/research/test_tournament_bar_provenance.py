"""The equities tournament bar must be RESOLVED, never written down.

`EquityTournament` carried `baseline_ic: float = 0.139` — v7's rank IC as
measured before ADR-028 (2026-08-04) found the trainer had sampled dates
positionally inside a per-ticker loop, so a cross-sectional ranker was scored on
"cross-sections" holding a median ~27 names out of 439. The corrected figures are
`rank_ic 0.0474` and a gate bar of `0.0563`; `0.139` was retired to
`invalidated_metrics_pre_2026_08_04` IN THE SAME FILE.

The literal did not move, because a literal has nothing to move it. It remained
the auto-prune and promotion threshold for equities — `STATIC_BASELINE_RELIABLE`
was hand-set `True` and vouched for it — so challengers were judged against a bar
~2.9x the deployed model's corrected performance. Measured on the 2026-09-01
roster: 1 of 173 scored rounds cleared 0.139, 16 cleared 0.0563, and promotion
required 0.149 against a best-ever 0.1437 — unreachable by construction.

These tests pin the three properties that make that unrepeatable: the bar is
read from metadata, every unresolvable case fails CLOSED, and the retired number
is never reachable.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.research.tournament import (
    ChallengerSpec,
    CryptoTournament,
    EquityTournament,
    NFLTournament,
    ReasonCode,
    RoundResult,
    Tournament,
    WeatherTournament,
)

RETIRED_BAR = 0.139
CORRECTED_GATE_BAR = 0.0563
DEPLOYED_ARTIFACT_IC = 0.0474


def _real_metadata() -> dict:
    return json.loads(Path("models/equities_v7/metadata.json").read_text())


def _tourney(tmp_path: Path, meta: dict | None = None, **kw) -> EquityTournament:
    if meta is not None:
        p = tmp_path / "metadata.json"
        p.write_text(json.dumps(meta))
        kw["bar_metadata_path"] = p
    return EquityTournament(state_path=tmp_path / "state.json", **kw)


def _seed(t: EquityTournament, name: str, ic: float, n: int = 6) -> None:
    t.register_challenger(ChallengerSpec(name=name))
    for i in range(n):
        t.record_round(
            RoundResult(
                challenger_name=name,
                round_at=f"2026-{1 + i:02d}-07",  # real, distinct, monthly
                ic=ic,
                n_observations=100,
                n_tickers=50,
            )
        )


class TestBarResolvesFromMetadata:
    def test_the_bar_is_the_gate_bar_not_the_artifact(self, tmp_path: Path) -> None:
        """GATE ON THE RECIPE, REPORT THE ARTIFACT.

        `gate_bar_rank_ic` is the incumbent's recipe retrained on the current
        basis; `metrics.rank_ic` is what the deployed weights score. Gating on
        the artifact would be a second fictional bar in the OPPOSITE direction —
        a bar that is too low promotes worse models exactly as reliably as one
        that is too high promotes nothing.
        """
        t = _tourney(tmp_path)
        assert t.baseline_ic == pytest.approx(CORRECTED_GATE_BAR)
        assert t.baseline_ic != pytest.approx(DEPLOYED_ARTIFACT_IC)
        assert t._bar.basis == "shared_calendar_cross_section"
        assert t.STATIC_BASELINE_RELIABLE is True

    def test_the_retired_bar_is_never_returned(self, tmp_path: Path) -> None:
        """The retired figure still lives in the metadata, under its own key.

        A consumer that walks the file loosely will eventually find it again, so
        this pins that the resolver does not — even though 0.139 is right there.
        """
        meta = _real_metadata()
        assert meta["metrics"]["invalidated_metrics_pre_2026_08_04"]["rank_ic"] == pytest.approx(
            0.139116
        ), "precondition: the retired value is still present in the file"
        t = _tourney(tmp_path, meta)
        assert t.baseline_ic is not None
        assert abs(t.baseline_ic - RETIRED_BAR) > 0.05

    def test_static_reliable_is_derived_not_declared(self, tmp_path: Path) -> None:
        """The flag must re-evaluate itself, because the hand-set one did not.

        `STATIC_BASELINE_RELIABLE = True` was a standing assertion about a number
        nobody re-checked; it kept vouching for 0.139 after ADR-028 retired it.
        """
        meta = _real_metadata()
        meta["metrics"].pop("gate_bar_rank_ic")
        assert _tourney(tmp_path, meta).STATIC_BASELINE_RELIABLE is False
        assert _tourney(tmp_path).STATIC_BASELINE_RELIABLE is True


class TestUnresolvableBarFailsClosed:
    """Each null, measured. A control whose null was never observed is a hope."""

    @pytest.mark.parametrize(
        "label,mutate",
        [
            ("bar absent", lambda m: m["metrics"].pop("gate_bar_rank_ic")),
            ("basis absent", lambda m: m["metrics"].pop("gate_bar_basis")),
            ("basis foreign", lambda m: m["metrics"].update(gate_bar_basis="per_ticker_phase")),
            ("bar negative", lambda m: m["metrics"].update(gate_bar_rank_ic=-0.05)),
            ("bar not a number", lambda m: m["metrics"].update(gate_bar_rank_ic="high")),
        ],
    )
    def test_bar_does_not_resolve(self, tmp_path: Path, label: str, mutate) -> None:
        meta = _real_metadata()
        mutate(meta)
        t = _tourney(tmp_path, meta)
        assert t._bar.resolved is False, label
        assert t._bar.reason, "a refusal must carry its reason"
        assert t.STATIC_BASELINE_RELIABLE is False, label

    def test_absent_metadata_file_is_soft_but_unresolved(self, tmp_path: Path) -> None:
        """Fail-soft on IO, fail-closed on meaning: no raise, and no bar."""
        t = EquityTournament(
            state_path=tmp_path / "state.json",
            bar_metadata_path=tmp_path / "does-not-exist.json",
        )
        assert t._bar.resolved is False
        assert t.STATIC_BASELINE_RELIABLE is False

    def test_an_explicit_zero_bar_RESOLVES(self, tmp_path: Path) -> None:
        """`gate_bar_rank_ic: 0.0` is a real claim, not an absence.

        `is not None`, not truthiness — `or` would silently substitute a
        different number for a recipe that genuinely has no measurable skill.
        """
        meta = _real_metadata()
        meta["metrics"]["gate_bar_rank_ic"] = 0.0
        t = _tourney(tmp_path, meta)
        assert t._bar.resolved is True
        assert t.baseline_ic == pytest.approx(0.0)

    def test_prune_refuses_rather_than_pruning_against_nothing(self, tmp_path: Path) -> None:
        meta = _real_metadata()
        meta["metrics"].pop("gate_bar_rank_ic")
        t = _tourney(tmp_path, meta)
        _seed(t, "winner", 0.30)
        _seed(t, "loser", -0.20)
        assert t.prune_underperformers() == [], "no bar must mean no deactivation"
        assert {c.name for c in t.list_challengers(active_only=True)} == {"winner", "loser"}

    def test_promotion_refuses_with_its_own_reason_code(self, tmp_path: Path) -> None:
        """NO_BASELINE_BAR, not MEAN_IC_BELOW_BAR.

        The latter asserts a comparison happened. Collapsing the two would record
        a measurement that was never taken.
        """
        meta = _real_metadata()
        meta["metrics"].pop("gate_bar_rank_ic")
        t = _tourney(tmp_path, meta)
        _seed(t, "strong", 0.30)
        entry = next(e for e in t.compute_leaderboard() if e.challenger_name == "strong")
        ok, reason = t.is_auto_promotable(entry)
        assert ok is False
        assert reason.code is ReasonCode.NO_BASELINE_BAR


class TestTheDefectItself:
    def test_a_challenger_between_the_bars_is_no_longer_pruned(self, tmp_path: Path) -> None:
        """The regression, stated as behaviour rather than as a constant.

        0.10 is roughly DOUBLE the deployed model's corrected rank IC (0.0474)
        and clears the corrected gate bar (0.0563) — yet it sits below the
        retired 0.139, so the fossil bar deactivated it.
        """
        assert DEPLOYED_ARTIFACT_IC < CORRECTED_GATE_BAR < 0.10 < RETIRED_BAR

        # Reconstruct the WORLD as it was, not via the constructor override —
        # an override is now deliberately un-vouched-for and cannot prune, so it
        # can no longer demonstrate the defect. A metadata file carrying 0.139 on
        # a valid basis is what the resolver actually saw before the rebaseline.
        fossil_meta = _real_metadata()
        fossil_meta["metrics"]["gate_bar_rank_ic"] = RETIRED_BAR
        fossil_path = tmp_path / "fossil_metadata.json"
        fossil_path.write_text(json.dumps(fossil_meta))
        fossil = EquityTournament(
            state_path=tmp_path / "fossil.json", bar_metadata_path=fossil_path
        )
        assert fossil.baseline_ic == pytest.approx(RETIRED_BAR)
        _seed(fossil, "winner", 0.30)
        _seed(fossil, "between", 0.10)
        assert fossil.prune_underperformers() == ["between"], "precondition: the old bar pruned it"

        fixed = EquityTournament(state_path=tmp_path / "fixed.json")
        _seed(fixed, "winner", 0.30)
        _seed(fixed, "between", 0.10)
        assert fixed.prune_underperformers() == []

    def test_the_equities_bar_has_no_default_at_all(self) -> None:
        """The PRIMARY check, and the one that catches the original offender.

        The text scrape below never looked at ``Tournament.__init__`` — where
        ``baseline_ic: float = 0.139`` actually lived for four weeks. Asking the
        signature instead is exact, and cannot be evaded by a module-level
        constant, a line continuation, or a renamed intermediate.
        """
        import inspect

        for cls in (Tournament, EquityTournament):
            default = inspect.signature(cls.__init__).parameters["baseline_ic"].default
            assert default is None, (
                f"{cls.__name__}.__init__ defaults baseline_ic to {default!r} — the "
                "equities bar must be resolved from metadata, not written down"
            )

    def test_no_numeric_literal_is_assigned_to_baseline_ic_for_equities(self) -> None:
        """Secondary tripwire, not proof.

        A text scrape has known holes (line continuations, an intermediate
        constant, docstrings). It is kept because it is cheap and catches the
        obvious regression; the signature check above is the real assertion.
        """
        src = Path("src/sibyl/research/tournament.py").read_text()
        cls = src.split("class EquityTournament(", 1)[1].split("\nclass ", 1)[0]
        offenders = []
        for line in cls.splitlines():
            code = line.split("#", 1)[0]  # PROSE MAY DISCUSS 0.139; code may not use it
            if "baseline_ic" not in code or "=" not in code:
                continue
            rhs = code.split("=")[-1]
            if any(ch.isdigit() for ch in rhs):
                offenders.append(line.strip())
        assert not offenders, f"equities bar must be resolved, not written down: {offenders}"


class TestTheNullsThatWereNotMeasured:
    """Branches the first draft added but never exercised.

    A control whose null has never been observed is an assertion of hope. Each
    of these reddens if its guard is deleted.
    """

    @pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
    def test_non_finite_bars_refuse(self, tmp_path: Path, bad: float) -> None:
        """Reachable from a real file: json.loads accepts bare NaN/Infinity."""
        assert json.loads('{"x": NaN}')["x"] != json.loads('{"x": NaN}')["x"]
        meta = _real_metadata()
        meta["metrics"]["gate_bar_rank_ic"] = bad
        assert _tourney(tmp_path, meta)._bar.resolved is False

    @pytest.mark.parametrize("bad", [True, False])
    def test_a_boolean_cannot_counterfeit_a_bar(self, tmp_path: Path, bad: bool) -> None:
        """`bool` is an `int` subclass, so JSON `false` would float() to a 0.0 bar.

        That matters BECAUSE an explicit 0.0 is honoured as a real claim: a
        boolean would resolve to a bar every challenger clears.
        """
        meta = _real_metadata()
        meta["metrics"]["gate_bar_rank_ic"] = bad
        assert _tourney(tmp_path, meta)._bar.resolved is False

    def test_a_bar_above_one_refuses(self, tmp_path: Path) -> None:
        """A decimal slip (5.63 for 0.0563) would prune the entire board."""
        meta = _real_metadata()
        meta["metrics"]["gate_bar_rank_ic"] = 5.63
        assert _tourney(tmp_path, meta)._bar.resolved is False

    def test_a_malformed_metrics_block_does_not_raise(self, tmp_path: Path) -> None:
        """The docstring promises no exception; a truthy non-dict once broke it."""
        for shape in ([1, 2, 3], "metrics", 7):
            meta = _real_metadata()
            meta["metrics"] = shape
            t = _tourney(tmp_path, meta)  # must not raise
            assert t._bar.resolved is False

    def test_the_refusal_PROPAGATES_to_the_bar_in_use(self, tmp_path: Path) -> None:
        """Pinning `_bar.resolved is False` alone would not prove this."""
        meta = _real_metadata()
        meta["metrics"].pop("gate_bar_rank_ic")
        t = _tourney(tmp_path, meta)
        assert t.baseline_ic is None
        assert t._baseline_reference_ic() is None


class TestAnExplicitOverrideIsHonouredButNotVouchedFor:
    """An override is a deliberate act; the incident was an invisible default.

    An earlier revision made an override un-prunable while
    `_baseline_reference_ic()` still returned it, so the number the code called
    "never vouched for" was the live PROMOTION bar and prune refused the same
    value promotion compared against. That asymmetry was worse than either
    consistent answer. A validated override is now used by both; what it does
    not inherit is the measured bar's PROVENANCE.
    """

    def test_it_is_used_by_prune_and_promotion_alike(self, tmp_path: Path) -> None:
        t = EquityTournament(state_path=tmp_path / "s.json", baseline_ic=RETIRED_BAR)
        assert t.baseline_ic == pytest.approx(RETIRED_BAR)
        assert t.STATIC_BASELINE_RELIABLE is True
        assert t._baseline_reference_ic() == pytest.approx(RETIRED_BAR), (
            "prune and promotion must compare against the same number"
        )

    def test_it_is_never_attributed_to_the_metadata(self, tmp_path: Path) -> None:
        """The audit trail must not claim metadata supplied a caller's number.

        The stamp is read to re-adjudicate past prunes after a bar is
        invalidated; a false provenance corrupts exactly that query.
        """
        t = EquityTournament(state_path=tmp_path / "s.json", baseline_ic=RETIRED_BAR)
        assert "metadata.json" not in t._static_bar_source()
        assert "override" in t._static_bar_source()
        assert "unverified" in t._static_bar_source()

    @pytest.mark.parametrize(
        "bad,why",
        [
            (True, "a boolean is an int subclass, so it would become a 1.0 bar"),
            (float("nan"), "every comparison against NaN is false"),
            (float("inf"), "nothing could ever clear it"),
            (-0.05, "a negative bar inverts every comparison"),
            (5.63, "a decimal slip would prune the whole board"),
        ],
    )
    def test_an_invalid_override_is_REFUSED_at_construction(
        self, tmp_path: Path, bad: object, why: str
    ) -> None:
        """The numeric guards existed only on the resolved path.

        They were written for metadata and left off the constructor — the path
        the tests and every ad-hoc caller actually use. A guard on one branch of
        two is not a guard.
        """
        with pytest.raises(ValueError, match="not a usable bar"):
            EquityTournament(state_path=tmp_path / "s.json", baseline_ic=bad)


class TestClassLevelAccessRefuses:
    def test_class_access_raises_rather_than_returning_something_truthy(self) -> None:
        """A truthy descriptor would enable auto-prune for EVERY domain."""
        with pytest.raises(AttributeError, match="instance-only"):
            _ = Tournament.STATIC_BASELINE_RELIABLE
        with pytest.raises(AttributeError, match="instance-only"):
            _ = EquityTournament.STATIC_BASELINE_RELIABLE


class TestNonEquityDomainsAreUnaffected:
    """Nothing proved this before; the binary bars must not move."""

    @pytest.mark.parametrize(
        "cls,expected",
        [(CryptoTournament, 0.75), (NFLTournament, 0.636)],
    )
    def test_binary_domain_bars_are_unchanged(self, cls, expected: float) -> None:
        t = cls()
        assert t.baseline_ic == pytest.approx(expected)
        assert t._baseline_reference_ic() is not None
        assert t.STATIC_BASELINE_RELIABLE is False, (
            "their 1-Brier constants sit far above live skill; pruning against "
            "them would over-deactivate"
        )

    def test_weather_has_no_static_fallback_bar(self, tmp_path: Path) -> None:
        """weather-venue-bar-v1 dropped the 0.80 fallback: it was minted under the
        retired jsonl labels. Before the baseline scores there is NO bar, not a guess."""
        t = WeatherTournament(state_path=tmp_path / "weather_state.json")
        assert t.baseline_ic is None
        assert t._baseline_reference_ic() is None
        assert t.STATIC_BASELINE_RELIABLE is False
