"""The promotion gate must refuse to compare two numbers from different measurements.

For four months this logic lived in a shell heredoc where nothing exercised it, and
it divided a fresh candidate IC by a frozen incumbent with a hardcoded `or 0.139`
fallback and no basis check. v7's 0.139 was minted on ~115-name pseudo-cross-sections
against a 439-name universe, so no candidate could clear it, so the gate never fired,
so nobody looked at the bar (ADR-028; third sighting of the ADR-024 anti-pattern).
"""

from __future__ import annotations

import json

import pytest

from sibyl.autopilot.equities_gate import PROMOTE_RATIO, decide, main

_BASIS = "shared_calendar_cross_section"


def _meta(ic: float, basis: str | None = _BASIS) -> dict:
    m: dict = {"rank_ic": ic}
    if basis is not None:
        m["basis"] = basis
    return {"metrics": m}


class TestTheBasisGate:
    """The structural fix: an unlabelled or mismatched basis cannot be compared."""

    def test_matching_basis_and_a_better_candidate_promotes(self):
        d = decide(_meta(0.0563), _meta(0.0474))
        assert d.promote
        assert d.ratio == pytest.approx(0.0563 / 0.0474)
        assert d.basis == _BASIS

    def test_a_mismatched_basis_is_REJECTED_however_good_the_candidate(self):
        """The exact historical failure: a candidate scored one way, an incumbent
        frozen another. Even a candidate 10x better must not promote on a ratio
        that spans two measurements."""
        d = decide(_meta(1.0, "shared_calendar_cross_section"), _meta(0.1, "per_ticker_phase"))
        assert not d.promote
        assert "BASIS MISMATCH" in d.reason

    @pytest.mark.parametrize(
        ("new_basis", "prod_basis"),
        [(None, _BASIS), (_BASIS, None), (None, None)],
    )
    def test_a_missing_basis_on_either_side_is_REJECTED(self, new_basis, prod_basis):
        d = decide(_meta(0.99, new_basis), _meta(0.01, prod_basis))
        assert not d.promote
        assert "basis missing" in d.reason

    def test_the_pre_rebaseline_world_would_now_be_refused(self):
        """v7's metadata carried NO basis before 2026-08-04. Feeding the historical
        shapes in must refuse rather than silently produce the old ratio."""
        legacy_prod = {"metrics": {"rank_ic": 0.139116, "n_periods": 148, "n_test": 17070}}
        candidate = {"metrics": {"rank_ic": 0.092, "basis": _BASIS}}
        assert not decide(candidate, legacy_prod).promote


class TestNoHardcodedFallback:
    """`prod_ic = _rank_ic(prod) or 0.139` restored the invalidated bar exactly when
    the read failed — the failure mode was silent and favoured rejecting everything."""

    def test_a_zero_incumbent_does_not_fall_back_to_a_constant(self):
        d = decide(_meta(0.05), _meta(0.0))
        assert not d.promote
        assert "refusing to divide" in d.reason
        assert d.ratio is None

    def test_an_incumbent_with_no_ic_at_all_is_refused(self):
        d = decide(_meta(0.05), {"metrics": {"basis": _BASIS}})
        assert not d.promote

    def test_no_module_hardcodes_the_invalidated_bar(self):
        """0.139 must not reappear as a DEFAULT in the decision path.

        Asserted on executable code, not on any mention — the docstring quotes the
        old `or 0.139` line deliberately, and a bare substring check would forbid
        recording why the fix exists. (Wrote it that way first; the test caught it.)
        """
        import ast
        import inspect
        from pathlib import Path

        import sibyl.autopilot.equities_gate as mod

        tree = ast.parse(Path(mod.__file__).read_text())
        # strip docstrings/comments by walking only literal numbers in real code
        literals = [
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, (int, float))
        ]
        assert 0.139 not in literals
        assert 0.139116 not in literals
        # and the specific `or <constant>` shape that caused it
        assert " or 0.1" not in inspect.getsource(mod.decide)


class TestTheRatioRule:
    @pytest.mark.parametrize(
        ("new_ic", "expected"),
        [(0.0474, True), (0.0474 * PROMOTE_RATIO, True), (0.0474 * 0.90, False), (0.0, False)],
    )
    def test_threshold(self, new_ic, expected):
        assert decide(_meta(new_ic), _meta(0.0474)).promote is expected

    def test_the_rendered_output_carries_the_basis(self):
        """The operator reads this line; it must say WHICH measurement it compared."""
        out = decide(_meta(0.06), _meta(0.0474)).render()
        assert "PROMOTION_DECISION=PROMOTE" in out
        assert _BASIS in out

    def test_a_refusal_renders_its_reason_not_a_bare_reject(self):
        out = decide(_meta(0.06, None), _meta(0.0474)).render()
        assert "PROMOTION_DECISION=REJECT" in out
        assert "basis missing" in out


class TestCliShim:
    """The shell greps stdout for PROMOTION_DECISION= — every path must emit one."""

    def _write(self, tmp_path, name, meta):
        p = tmp_path / name
        p.write_text(json.dumps(meta))
        return str(p)

    def test_promote_path(self, tmp_path, capsys):
        a = self._write(tmp_path, "new.json", _meta(0.06))
        b = self._write(tmp_path, "prod.json", _meta(0.0474))
        assert main([a, b]) == 0
        assert "PROMOTION_DECISION=PROMOTE" in capsys.readouterr().out

    def test_an_unreadable_file_still_emits_a_decision(self, tmp_path, capsys):
        b = self._write(tmp_path, "prod.json", _meta(0.0474))
        assert main([str(tmp_path / "missing.json"), b]) == 1
        assert "PROMOTION_DECISION=REJECT" in capsys.readouterr().out

    def test_malformed_json_still_emits_a_decision(self, tmp_path, capsys):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json")
        b = self._write(tmp_path, "prod.json", _meta(0.0474))
        assert main([str(bad), b]) == 1
        assert "PROMOTION_DECISION=REJECT" in capsys.readouterr().out

    def test_wrong_arity_still_emits_a_decision(self, capsys):
        assert main([]) == 2
        assert "PROMOTION_DECISION=REJECT" in capsys.readouterr().out


class TestTheShippedIncumbent:
    """The rebaselined v7 metadata must actually be comparable by this gate."""

    def test_v7_metadata_carries_a_basis_and_the_preserved_original(self):
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        meta = json.loads((repo / "models/equities_v7/metadata.json").read_text())
        m = meta["metrics"]
        assert m["basis"] == _BASIS
        assert m["rank_ic"] == pytest.approx(0.0474)
        # the invalidated number is kept, but NOT where a reader would mistake it
        assert m["invalidated_metrics_pre_2026_08_04"]["rank_ic"] == pytest.approx(0.139116)

    def test_a_candidate_on_the_same_basis_can_now_actually_clear_it(self):
        """The point of the rebaseline: the gate is REACHABLE again.

        A candidate at 0.0563 clears the shipped bar — which is itself 0.0563, so
        this asserts reachability (ratio >= PROMOTE_RATIO), NOT that anything has
        been shown to beat v7. An earlier version of this docstring said "0.0563
        against the rebaselined 0.0474", which stopped being true the moment the bar
        moved to `gate_bar_rank_ic`; see
        `TestGateOnRecipeReportArtifact.test_the_0563_run_no_longer_clears_its_own_bar`
        for the parity assertion that keeps the withdrawn claim from creeping back.
        """
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        prod = json.loads((repo / "models/equities_v7/metadata.json").read_text())
        assert decide(_meta(0.0563), prod).promote


class TestGateOnRecipeReportArtifact:
    """The bar must be the incumbent's RECIPE, not its deployed weights.

    A panel called gating on the artifact a second fictional bar in the opposite
    direction: v7's weights were fit on fragmented cross-sections, so scoring them
    on the full 431-name field handicaps them, and a candidate clearing that
    handicapped number has not been shown to beat the recipe. A bar that is too LOW
    promotes worse models as reliably as one too high promotes nothing.
    """

    def test_the_gate_bar_wins_over_the_artifact_number(self):
        prod = {
            "metrics": {
                "basis": _BASIS,
                "rank_ic": 0.0474,  # deployed artifact — REPORTING
                "gate_bar_rank_ic": 0.0563,  # recipe rebaselined — THE BAR
            }
        }
        # Beats the handicapped artifact but NOT the recipe -> must not promote.
        assert not decide(_meta(0.0500), prod).promote
        d = decide(_meta(0.0500), prod)
        assert d.prod_ic == pytest.approx(0.0563)

    def test_a_candidate_that_beats_the_RECIPE_promotes(self):
        prod = {"metrics": {"basis": _BASIS, "rank_ic": 0.0474, "gate_bar_rank_ic": 0.0563}}
        assert decide(_meta(0.060), prod).promote

    def test_without_a_gate_bar_it_falls_back_to_rank_ic(self):
        """Books that have not been rebaselined still compare on what they have."""
        d = decide(_meta(0.060), _meta(0.0474))
        assert d.prod_ic == pytest.approx(0.0474)

    def test_the_shipped_v7_metadata_carries_both_numbers_distinctly(self):
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        m = json.loads((repo / "models/equities_v7/metadata.json").read_text())["metrics"]
        assert m["rank_ic"] == pytest.approx(0.0474)
        assert m["gate_bar_rank_ic"] == pytest.approx(0.0563)
        # and the two bases are named, so nobody has to infer them again
        assert m["artifact_trained_on_basis"] == "per_ticker_phase"
        assert m["artifact_scored_on_basis"] == _BASIS

    def test_the_0563_run_no_longer_clears_its_own_bar(self):
        """It IS the bar. Pinning this stops the withdrawn 'a candidate already beats
        the incumbent' claim from creeping back: 0.0563 vs 0.0563 is parity."""
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        prod = json.loads((repo / "models/equities_v7/metadata.json").read_text())
        assert decide(_meta(0.0563), prod).ratio == pytest.approx(1.0)
