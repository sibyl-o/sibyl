"""The promotion gate must refuse to compare two numbers from different measurements.

For four months this logic lived in a shell heredoc where nothing exercised it, and
it divided a fresh candidate IC by a frozen incumbent with a hardcoded `or 0.139`
fallback and no basis check. v7's 0.139 was minted on ~115-name pseudo-cross-sections
against a 439-name universe, so no candidate could clear it, so the gate never fired,
so nobody looked at the bar (ADR-028; third sighting of the ADR-024 anti-pattern).
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from sibyl.autopilot.equities_gate import PROMOTE_RATIO, decide, main

_BASIS = "shared_calendar_cross_section"

#: The rank-IC IR every fixture records by default, on BOTH sides, so a test about
#: the IC ratio sits at IR parity (ratio 1.0) and cannot be decided by the IR bar.
#: It is the v7 recipe bar's IR, so a recipe-branch fixture built with it is the
#: shipped bar. The IR bar's own tests set it explicitly.
_IR = 1.88

#: The validation geometry every fixture records by default: the weekly unit's
#: `--val-years 3` (#2539). The candidate records it top-level (`trainer.py` stamps
#: `val_years` from its config); a recipe bar records it as `gate_bar_val_years`.
_VAL_YEARS = 3

#: The REST of the split-geometry fingerprint every fixture records by default: the
#: v7 recipe's 12-month test window, 2-year training window, 252-trading-day label
#: and every-5th-trading-day sampling, plus the split algorithm, the window mode
#: and the effective purge embargo. `trainer.py` stamps the four integers top-level
#: from its config (the 2026-10-12 vy3 challenger on gmk records 12 / 2 / 252 / 5,
#: read 2026-10-15T06:46:37Z and, for `sample_frequency_days`, 07:27:45Z). It does
#: NOT stamp the other three at this base: the sibling window-purge PR (#2564) adds
#: them — `split_algorithm` (the current split is `val_cal_purge_v1`),
#: `expanding_window` (a bool) and `purge_embargo_days_effective` (the calendar-day
#: embargo the split actually used: at h=252 with no override, (252*7+4)//5 = 353).
#: A fixture carrying them models the trainer AFTER that PR; `_VY3` below is the
#: real artifact and carries none of them.
_TEST_MONTHS = 12
_TRAIN_YEARS = 2
_HORIZON = 252
_SAMPLE_FREQUENCY = 5
_SPLIT = "val_cal_purge_v1"
_EXPANDING = False
_EMBARGO = 353
#: The integer fields `trainer.py` stamps TODAY.
_INT_GEOMETRY: dict[str, int] = {
    "test_months": _TEST_MONTHS,
    "train_years": _TRAIN_YEARS,
    "target_horizon_days": _HORIZON,
    "sample_frequency_days": _SAMPLE_FREQUENCY,
}
#: The candidate's (top-level) and the fallback artifact's spelling of the
#: fingerprint, in the order `decide()` checks it.
_SPLIT_GEOMETRY: dict[str, object] = {
    "test_months": _TEST_MONTHS,
    "train_years": _TRAIN_YEARS,
    "target_horizon_days": _HORIZON,
    "split_algorithm": _SPLIT,
    "sample_frequency_days": _SAMPLE_FREQUENCY,
    "expanding_window": _EXPANDING,
    "purge_embargo_days_effective": _EMBARGO,
}
#: The fields the trainer does NOT stamp at this base (#2564 adds them), in check
#: order. A test of the real trainer output set-defaults these, never overwrites.
_PENDING_GEOMETRY: tuple[str, ...] = (
    "split_algorithm",
    "expanding_window",
    "purge_embargo_days_effective",
)
#: The split algorithms the gate accepts — the two #2564 names, EXACTLY.
_ALGORITHMS = frozenset({"val_cal_purge_v1", "window_purge_v1"})
#: The recipe bar's spelling: `metrics.gate_bar_<field>`.
_BAR_SPLIT_GEOMETRY: dict[str, object] = {f"gate_bar_{k}": v for k, v in _SPLIT_GEOMETRY.items()}


def _meta(
    ic: float,
    basis: str | None = _BASIS,
    *,
    provenance: bool = True,
    ir: object = _IR,
    val_years: object = _VAL_YEARS,
    split_geometry: bool = True,
) -> dict:
    """Metadata in the shape `equities/trainer.py` actually writes.

    The artifact provenance fields are included BY DEFAULT because the trainer
    stamps `basis`, `artifact_trained_on_basis` and `artifact_scored_on_basis`
    from one constant, so every freshly fit book has all three. The earlier
    fixture emitted only `basis`, which is a shape no producer creates — and
    tests built on an impossible shape cannot tell you what the gate does to
    real books.

    `metrics.rank_ic_ir` and top-level `val_years` are included by default for
    the same reason: the trainer's cross-sectional evaluator writes `rank_ic_ir`
    beside `rank_ic`, and `_save_artifacts` stamps `val_years` from its config.
    The gate compares both (the IR bar and the validation geometry), so a
    fixture without them would be refused for a reason unrelated to its test.

    `provenance=False` returns the un-stamped shape deliberately, for the tests
    that assert what happens when provenance is missing; `ir=None` and
    `val_years=None` omit those fields for the same purpose.

    The rest of the split-geometry fingerprint (`_SPLIT_GEOMETRY`) is stamped
    top-level too, for the same reason as `val_years`; `split_geometry=False`
    omits all of it, and a test about ONE field pops or rewrites it on the result.
    """
    m: dict = {"rank_ic": ic}
    if ir is not None:
        m["rank_ic_ir"] = ir
    if basis is not None:
        m["basis"] = basis
        if provenance:
            m["artifact_trained_on_basis"] = basis
            m["artifact_scored_on_basis"] = basis
    meta: dict = {"metrics": m}
    if val_years is not None:
        meta["val_years"] = val_years
    if split_geometry:
        meta.update(_SPLIT_GEOMETRY)
    return meta


def _recipe_bar(
    *,
    bar_ic: object = 0.0563,
    bar_ir: object = _IR,
    bar_val_years: object = _VAL_YEARS,
    artifact_ic: float = 0.0474,
    **extra: object,
) -> dict:
    """An incumbent on the RECIPE branch: the shipped v7 shape plus a geometry label.

    `bar_ir=None` / `bar_val_years=None` omit that field. The artifact's own
    provenance is v7's handicapped one, so this incumbent can only ever be
    compared through its recipe bar. Top-level `val_years` is the deployed
    ARTIFACT's (v7 was trained at 1), not the bar's, and it is set to 1 on
    purpose: a gate that read it as the bar's geometry would refuse every
    matching candidate below.

    The bar's split-geometry fingerprint (`_BAR_SPLIT_GEOMETRY`) is recorded by
    default; pass `gate_bar_<field>=...` through `extra` to change one (`None` is
    absence, as for every gate field). The artifact records NO top-level
    fingerprint here, so a gate that read the artifact's fields as the recipe
    bar's would find none and refuse every matching candidate below.
    """
    m: dict = {
        "rank_ic": artifact_ic,
        "rank_ic_ir": 1.3309,
        "basis": _BASIS,
        "gate_bar_rank_ic": bar_ic,
        "gate_bar_basis": _BASIS,
        "artifact_trained_on_basis": "per_ticker_phase",
        "artifact_scored_on_basis": _BASIS,
        **_BAR_SPLIT_GEOMETRY,
    }
    if bar_ir is not None:
        m["gate_bar_rank_ic_ir"] = bar_ir
    if bar_val_years is not None:
        m["gate_bar_val_years"] = bar_val_years
    m.update(extra)
    return {"metrics": m, "val_years": 1}


def _shipped_v7(*, label_val_years: int | None = None, label_split_geometry: bool = False) -> dict:
    """The REAL incumbent metadata from the repo (byte-identical to gmk's, 2026-10-14).

    It records NO `gate_bar_val_years` and none of the split-geometry fingerprint.
    `label_val_years` / `label_split_geometry` add them to a COPY, for the tests
    that ask what the gate does once the bar is re-measured and labelled — an
    operator decision this change does not make.
    """
    repo = Path(__file__).resolve().parents[3]
    prod = json.loads((repo / "models/equities_v7/metadata.json").read_text())
    if label_val_years is not None:
        prod["metrics"]["gate_bar_val_years"] = label_val_years
    if label_split_geometry:
        prod["metrics"].update(_BAR_SPLIT_GEOMETRY)
    return prod


#: The 2026-10-12 challenger `models/challengers/equities_v7_vy3/metadata.json` on
#: gmk (the v7 recipe at `--val-years 3`), its gate-relevant fields verbatim. The
#: old gate printed PROMOTE for it at ratio 98.70% with an IR half the bar's. Its
#: geometry was re-read on gmk 2026-10-15T06:46:37Z: val_years 3, test_months 12,
#: train_years 2, target_horizon_days 252, and NO `split_algorithm`; at 07:27:45Z:
#: sample_frequency_days 5, and NO `expanding_window` or
#: `purge_embargo_days_effective`.
_VY3 = {
    "metrics": {
        "rank_ic": 0.05557,
        "rank_ic_std": 0.059414,
        "rank_ic_ir": 0.9353,
        "n_periods": 50,
        "basis": _BASIS,
        "artifact_trained_on_basis": _BASIS,
        "artifact_scored_on_basis": _BASIS,
    },
    "val_years": 3,
    "test_months": 12,
    "train_years": 2,
    "target_horizon_days": 252,
    "sample_frequency_days": 5,
    "model_type": "lambdarank",
}
#: The same challenger as the trainer will stamp it once the window-purge PR lands:
#: plus `split_algorithm`, `expanding_window` and `purge_embargo_days_effective` for
#: the split it was actually trained under (val_cal_purge, a fixed window, no
#: embargo override at h=252). Used where a test needs the incident's NUMBERS to
#: reach the ratios against a labelled bar.
_VY3_STAMPED = {
    **_VY3,
    "split_algorithm": _SPLIT,
    "expanding_window": _EXPANDING,
    "purge_embargo_days_effective": _EMBARGO,
}


class _StubClassifier:
    """Enough of a model for `_save_artifacts` to serialize. No fit involved."""

    def save_model(self, path: str) -> None:
        Path(path).write_text("{}")


def _write_trainer_metadata(
    tmp_path: Path,
    *,
    val_years: int = _VAL_YEARS,
    target_horizon_days: int = _HORIZON,
    sample_frequency_days: int = _SAMPLE_FREQUENCY,
) -> dict:
    """Run the trainer's REAL artifact writer and read back its `metadata.json`.

    The producer-side tests asserted on `inspect.getsource(trainer)` substrings,
    justified by "building a real model here would take minutes". That premise is
    false for the part that matters: `_save_artifacts` takes the fitted model as
    an argument and does nothing but write files, and `__init__` loads no data.
    So the actual serialized output is one sub-second call away, and a substring
    search — which a mere COMMENT mentioning the key would satisfy — buys nothing.

    `metrics` carries `rank_ic_ir` because that is what the cross-sectional
    evaluator hands `_save_artifacts` (it computes `rank_ic`, `rank_ic_std` and
    `rank_ic_ir` together); `val_years` goes into the CONFIG, which is where the
    trainer stamps the top-level `val_years` from. So does `target_horizon_days`,
    set to the weekly recipe's 252 by default (the config's own default is 21),
    so the artifact's fingerprint is the one `_meta` candidates carry; and
    `sample_frequency_days`, at the config's (and v7's) default 5.
    """
    from sibyl.domains.equities.trainer import EquitiesModelTrainer, EquitiesTrainerConfig

    trainer = EquitiesModelTrainer(
        config=EquitiesTrainerConfig(
            mode="cross_sectional",
            output_dir=str(tmp_path),
            val_years=val_years,
            target_horizon_days=target_horizon_days,
            sample_frequency_days=sample_frequency_days,
        )
    )
    trainer._save_artifacts(
        classifier=_StubClassifier(),
        feature_names=["f1", "f2"],
        feature_importance={"f1": 1.0, "f2": 0.5},
        venn_abers=None,
        beta_cal=None,
        metrics={"rank_ic": 0.0563, "rank_ic_ir": _IR},
        boruta_result=None,
        n_features_original=2,
        training_time=1.0,
    )
    return json.loads((tmp_path / "metadata.json").read_text())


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
        d = decide(candidate, legacy_prod)
        assert not d.promote
        # PIN THE BRANCH. `not promote` alone is satisfied by ANY refusal, so this
        # would stay green if the basis gate were deleted and something unrelated
        # rejected the pair instead — which is how the sentinel shape survived.
        assert "basis missing" in d.reason


class TestNoHardcodedFallback:
    """`prod_ic = _rank_ic(prod) or 0.139` restored the invalidated bar exactly when
    the read failed — the failure mode was silent and favoured rejecting everything."""

    def test_a_zero_incumbent_does_not_fall_back_to_a_constant(self):
        d = decide(_meta(0.05), _meta(0.0))
        assert not d.promote
        assert "refusing to divide" in d.reason
        assert d.ratio is None

    def test_an_incumbent_with_no_ic_at_all_is_refused(self):
        """There is nothing to divide by — and THAT must be why it refuses.

        Written as `{"metrics": {"basis": _BASIS}}` this passed on a different
        branch entirely (unrecorded provenance), so it said nothing about the
        fallback it is named for and would have stayed green with the divide
        guard deleted. Provenance is supplied so the incumbent actually reaches
        the missing-IC check, and the reason is pinned so it cannot drift back.
        """
        prod = _meta(0.0)
        del prod["metrics"]["rank_ic"]
        d = decide(_meta(0.05), prod)
        assert not d.promote
        assert "refusing to divide" in d.reason
        assert d.ratio is None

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
        """The point of the rebaseline: the gate is REACHABLE — once the bar is labelled.

        A candidate at the bar (IC 0.0563, IR 1.88) clears it, so this asserts
        reachability (both ratios >= PROMOTE_RATIO), NOT that anything has been
        shown to beat v7. An earlier version of this docstring said "0.0563
        against the rebaselined 0.0474", which stopped being true the moment the bar
        moved to `gate_bar_rank_ic`; see
        `TestGateOnRecipeReportArtifact.test_the_0563_run_no_longer_clears_its_own_bar`
        for the parity assertion that keeps the withdrawn claim from creeping back.

        REACHABLE ONLY WITH GEOMETRY LABELS. The shipped bar records no
        `gate_bar_val_years` and no split fingerprint, so as shipped the gate
        refuses every candidate (`TestValidationGeometry.test_the_SHIPPED_bar_records_no_geometry`).
        The labels here are hypothetical, on a copy; recording real ones means
        re-measuring the recipe under the candidate's geometry.
        """
        prod = _shipped_v7(label_val_years=_VAL_YEARS, label_split_geometry=True)
        d = decide(_meta(0.0563, ir=1.88), prod)
        assert d.promote, d.reason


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
                "gate_bar_rank_ic_ir": _IR,  # the bar is IC AND IR
                "gate_bar_basis": _BASIS,  # and the bar states its OWN basis
                "gate_bar_val_years": _VAL_YEARS,
                **_BAR_SPLIT_GEOMETRY,  # and its own geometry
            }
        }
        # Beats the handicapped artifact but NOT the recipe -> must not promote.
        assert not decide(_meta(0.0500), prod).promote
        d = decide(_meta(0.0500), prod)
        assert d.prod_ic == pytest.approx(0.0563)
        assert d.ratio is not None and d.ratio < PROMOTE_RATIO, "rejected on the IC ratio"

    def test_a_candidate_that_beats_the_RECIPE_promotes(self):
        prod = {
            "metrics": {
                "basis": _BASIS,
                "rank_ic": 0.0474,
                "gate_bar_rank_ic": 0.0563,
                "gate_bar_rank_ic_ir": _IR,
                "gate_bar_basis": _BASIS,
                "gate_bar_val_years": _VAL_YEARS,
                **_BAR_SPLIT_GEOMETRY,
            }
        }
        assert decide(_meta(0.060), prod).promote

    def test_without_a_gate_bar_it_falls_back_to_rank_ic(self):
        """A FRESHLY TRAINED book compares on what the trainer stamped.

        The original docstring said "books that have not been rebaselined still
        compare on what they have", and that was wrong in a way that propagated:
        it was cited as the justification for letting an artifact with UNKNOWN
        provenance stand in as a bar. This test never modelled such a book —
        `_meta` supplies a `basis`, and a genuinely un-rebaselined book has none
        and is refused a gate earlier (17 of 18 books on disk are in that
        state).

        What it actually covers is the shape `trainer.py` produces: basis and
        both artifact-provenance fields stamped from one constant, no
        `gate_bar_rank_ic` (which is hand-recorded at a rebaseline). For a book
        just fit and scored the same way, the artifact IS the recipe on the
        current basis.
        """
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

    def test_the_bar_must_declare_its_OWN_basis(self):
        """The artifact-basis check does not cover the bar, which came from another run.

        Five panel legs found this independently and it is the sharpest finding of the
        review: leave the bar unbound and a future rebaseline can re-score the
        artifact, update `metrics.basis`, forget `gate_bar_rank_ic`, and produce a
        green-looking ratio against a stale foreign-basis bar — this ADR's own
        anti-pattern rebuilt behind a passing check. Free text in `gate_bar_source`
        is not something a program can compare.
        """
        prod = {
            "metrics": {
                "basis": _BASIS,
                "rank_ic": 0.0474,
                "gate_bar_rank_ic": 0.0563,
                "gate_bar_source": "prose that a program cannot check",
            }
        }
        d = decide(_meta(0.99), prod)
        assert not d.promote
        assert "gate_bar_basis is not" in d.reason

    def test_a_bar_from_a_DIFFERENT_basis_is_refused(self):
        prod = {
            "metrics": {
                "basis": _BASIS,  # artifact re-scored on the new basis...
                "rank_ic": 0.0474,
                "gate_bar_rank_ic": 0.0563,
                "gate_bar_basis": "per_ticker_phase",  # ...but the BAR is stale
            }
        }
        d = decide(_meta(0.99), prod)
        assert not d.promote
        assert "GATE BAR BASIS MISMATCH" in d.reason

    def test_an_explicit_zero_bar_is_not_swallowed_by_truthiness(self):
        """`get(...) or _rank_ic(...)` substituted the ARTIFACT number for an explicit
        `gate_bar_rank_ic: 0.0` — gating on exactly the value the surrounding comment
        rejects. A zero bar is a real claim ("this recipe has no measurable skill")
        and must refuse, not silently fall back to something more permissive."""
        prod = {
            "metrics": {
                "basis": _BASIS,
                "rank_ic": 0.0474,  # the tempting fallback
                "gate_bar_rank_ic": 0.0,
                "gate_bar_basis": _BASIS,
            }
        }
        d = decide(_meta(0.046), prod)
        assert not d.promote, "an explicit zero bar fell back to the artifact IC"
        assert "refusing to divide" in d.reason

    @pytest.mark.parametrize(("bar", "candidate"), [(-0.05, -0.10), (-0.05, -0.048)])
    def test_a_NEGATIVE_bar_is_refused_rather_than_inverting_the_comparison(self, bar, candidate):
        """A negative bar flips the sense of `ratio >= 0.95`.

        bar -0.05 against a candidate at -0.10 gives ratio 2.0, which clears the
        threshold and promotes a model twice as anti-predictive as the incumbent.
        `if not prod_ic` caught zero and absent but not the SIGN, because a negative
        float is truthy. Both directions are parametrized: the inverted-promote and
        the mirror case where a genuinely better (less negative) candidate would have
        been rejected.
        """
        prod = {"metrics": {"basis": _BASIS, "gate_bar_rank_ic": bar, "gate_bar_basis": _BASIS}}
        d = decide(_meta(candidate), prod)
        assert not d.promote
        assert "NEGATIVE" in d.reason
        assert d.ratio is None, "it must refuse BEFORE dividing, not report a ratio"

    def test_the_shipped_metadata_declares_the_bars_basis(self):
        """Adding the check without adding the field would refuse every candidate."""
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        m = json.loads((repo / "models/equities_v7/metadata.json").read_text())["metrics"]
        assert m["gate_bar_basis"] == _BASIS

    def test_the_0563_run_no_longer_clears_its_own_bar(self):
        """It IS the bar. Pinning this stops the withdrawn 'a candidate already beats
        the incumbent' claim from creeping back: 0.0563 vs 0.0563 is parity.

        On a geometry-labelled COPY of the shipped bar: as shipped it records no
        `gate_bar_val_years`, and the gate refuses before dividing."""
        d = decide(
            _meta(0.0563, ir=1.88),
            _shipped_v7(label_val_years=_VAL_YEARS, label_split_geometry=True),
        )
        assert d.ratio == pytest.approx(1.0)
        assert d.ir_ratio == pytest.approx(1.0)


class TestTheProducerSide:
    """A gate nothing can open is the same failure as a gate nothing can clear.

    `decide` refuses any comparison whose two sides do not both declare a `basis`.
    Nothing wrote one into new candidate metadata, so every future retrain would have
    been REJECTed forever with "basis missing" — an unclearable bar replaced by an
    unopenable gate. I tested only the side I had just changed; an expert panel found
    the other half. These tests exist so the two halves are pinned TOGETHER.
    """

    def test_the_trainer_declares_a_sampling_basis(self):
        from sibyl.domains.equities.trainer import SAMPLING_BASIS

        assert SAMPLING_BASIS == _BASIS

    def test_the_trainer_stamps_it_into_the_metadata_it_writes(self):
        """Asserted on the metadata-assembly expression, because building a real model
        here would take minutes. The BEHAVIOURAL half is the round-trip below."""
        import inspect

        from sibyl.domains.equities import trainer as mod

        src = inspect.getsource(mod)
        # Assert the STAMPING, not one exact source expression. The original
        # pinned the literal string `"metrics": {**metrics, "basis": SAMPLING_BASIS}`,
        # which broke the moment two more keys were added to the same dict and the
        # formatter split it across lines — a red test for a reformat, while the
        # behaviour it names was untouched. What matters is that the key is
        # written from the module constant.
        assert '"basis": SAMPLING_BASIS' in src, (
            "the trainer no longer stamps a basis into metadata.json — every "
            "candidate it produces will be refused by the gate with 'basis missing'"
        )
        assert "**metrics" in src, "the measured metrics must still be carried through"

    def test_a_freshly_stamped_candidate_can_actually_be_compared(self):
        """The round trip that matters: what the trainer writes must be something the
        gate will accept. Built from the trainer's own constant, so renaming the basis
        in one place and not the other fails here rather than in production."""
        from sibyl.domains.equities.trainer import SAMPLING_BASIS

        candidate = {
            "metrics": {"rank_ic": 0.070, "rank_ic_ir": 2.0, "basis": SAMPLING_BASIS},
            "val_years": _VAL_YEARS,
            **_SPLIT_GEOMETRY,
        }
        prod = {
            "metrics": {
                "basis": SAMPLING_BASIS,
                "rank_ic": 0.0474,
                "gate_bar_rank_ic": 0.0563,
                "gate_bar_rank_ic_ir": _IR,
                "gate_bar_basis": SAMPLING_BASIS,
                "gate_bar_val_years": _VAL_YEARS,
                **_BAR_SPLIT_GEOMETRY,
            }
        }
        d = decide(candidate, prod)
        assert d.promote, f"a freshly-trained candidate could not be compared: {d.reason}"
        assert d.prod_ic == pytest.approx(0.0563)

    def test_a_candidate_from_the_real_shipped_incumbent_is_comparable(self):
        """Comparable on a geometry-labelled COPY of the shipped bar — see
        `TestValidationGeometry` for what the unlabelled original does."""
        from sibyl.domains.equities.trainer import SAMPLING_BASIS

        prod = _shipped_v7(label_val_years=_VAL_YEARS, label_split_geometry=True)
        d = decide(
            {
                "metrics": {"rank_ic": 0.070, "rank_ic_ir": 2.0, "basis": SAMPLING_BASIS},
                "val_years": _VAL_YEARS,
                **_SPLIT_GEOMETRY,
            },
            prod,
        )
        assert d.promote, d.reason


class TestTheCliShimEmitsADecisionOnEveryPath:
    """The shell greps stdout for this line; a missing answer reads like a considered
    one. `decide` used to sit OUTSIDE the try, so valid JSON that is not an object
    parsed fine and then raised on `.get`."""

    @pytest.mark.parametrize("payload", ["[]", '"a string"', "null", "42"])
    def test_valid_json_that_is_not_an_object_still_emits_a_decision(
        self, payload, tmp_path, capsys
    ):
        bad = tmp_path / "bad.json"
        bad.write_text(payload)
        good = tmp_path / "prod.json"
        good.write_text(json.dumps(_meta(0.0474)))
        assert main([str(bad), str(good)]) == 1
        assert "PROMOTION_DECISION=REJECT" in capsys.readouterr().out


class TestAHandicappedArtifactIsNotABar:
    """The artifact fallback survives, but not when the artifact is DEPRESSED.

    A panel leg (OpenAI, HIGH) found `decide()` gating on `_rank_ic(prod_meta)`
    whenever `gate_bar_rank_ic` is absent, and reproduced a candidate promoting
    against v7's artifact IC of 0.0474 — which is exactly what
    `resolve_gate_bar`'s docstring calls "the mirror image of the bug this
    function exists to prevent."

    The obvious fix — refuse whenever there is no recipe bar — is wrong.
    `test_without_a_gate_bar_it_falls_back_to_rank_ic` exists because "books
    that have not been rebaselined still compare on what they have", and a
    blanket refusal makes every pre-`gate_bar_rank_ic` book permanently
    uncomparable: the unclearable-gate failure in mirror image.

    The doctrine's objection is narrower. v7's artifact number is depressed
    because its weights were fit on fragmented cross-sections and then scored on
    the full field. That condition is RECORDED in the metadata, so the gate can
    ask instead of assuming.
    """

    _HANDICAPPED = {
        "rank_ic": 0.0474,
        "basis": _BASIS,
        "artifact_trained_on_basis": "per_ticker_phase",
        "artifact_scored_on_basis": _BASIS,
    }

    def test_a_handicapped_artifact_is_refused_as_a_bar(self):
        d = decide(_meta(0.060), {"metrics": self._HANDICAPPED})
        assert not d.promote
        assert "HANDICAPPED" in d.reason
        assert d.prod_ic is None, "a refused bar must not be reported as one"

    def test_the_refusal_names_the_remedy(self):
        """'retrain the recipe on this basis' — not 'file a ticket'."""
        d = decide(_meta(0.060), {"metrics": self._HANDICAPPED})
        assert "gate_bar_rank_ic" in d.reason and "retrain" in d.reason.lower()

    def test_UNRECORDED_provenance_is_refused_not_assumed_clean(self):
        """Corrected: absence of a recorded handicap is not evidence of none.

        The first version of this fix fell back whenever no handicap was
        RECORDED, justified by `test_without_a_gate_bar_it_falls_back_to_rank_ic`
        and its docstring "books that have not been rebaselined still compare on
        what they have". That justification was inherited without checking, and
        it is false: that test builds its incumbent WITH a `basis`, while a
        genuinely un-rebaselined book has none and is refused one gate earlier.
        17 of the 18 equities books on disk are in that state.

        Decisive: before ADR-028, v7's own metadata carried no provenance and
        would have passed the permissive check — while being the exact artifact
        the doctrine was written about.
        """
        d = decide(_meta(0.060), {"metrics": {"rank_ic": 0.0474, "basis": _BASIS}})
        assert not d.promote
        assert "provenance is unknown" in d.reason
        assert d.prod_ic is None

    @pytest.mark.parametrize(
        "prov,why",
        [
            ({"artifact_trained_on_basis": _BASIS}, "only trained_on recorded"),
            ({"artifact_scored_on_basis": _BASIS}, "only scored_on recorded"),
            ({"artifact_trained_on_basis": "", "artifact_scored_on_basis": _BASIS}, "falsy"),
        ],
    )
    def test_PARTIAL_provenance_is_refused(self, prov: dict, why: str):
        """Half a record is not a record."""
        d = decide(_meta(0.060), {"metrics": {"rank_ic": 0.0474, "basis": _BASIS, **prov}})
        assert not d.promote, why
        assert "provenance is unknown" in d.reason

    def test_a_STALE_but_self_consistent_record_is_refused(self):
        """trained == scored, and neither is the basis being compared on.

        The nastiest shape: internally consistent provenance that describes a
        DIFFERENT measurement world. The first version passed it, because it
        only ever compared the two fields to each other.
        """
        d = decide(
            _meta(0.060),
            {
                "metrics": {
                    "rank_ic": 0.0474,
                    "basis": _BASIS,
                    "artifact_trained_on_basis": "per_ticker_phase",
                    "artifact_scored_on_basis": "per_ticker_phase",
                }
            },
        )
        assert not d.promote
        assert "still not this basis" in d.reason

    def test_a_matching_SENTINEL_does_not_read_as_clean(self):
        d = decide(
            _meta(0.060),
            {
                "metrics": {
                    "rank_ic": 0.0474,
                    "basis": _BASIS,
                    "artifact_trained_on_basis": "unknown",
                    "artifact_scored_on_basis": "unknown",
                }
            },
        )
        assert not d.promote
        # PIN THE BRANCH, and pin the RIGHT one. This asserted only `not promote`
        # and was then pinned to "still not this basis" — the stale-basis check,
        # which is where the refusal came from while there was no sentinel
        # handling at all. Either way the test said nothing about sentinels,
        # which is how the all-three-sentinel shape survived to be found by a
        # panel. The label is now rejected as a PLACEHOLDER, before any equality
        # is evaluated, and that is what this names.
        assert "is a placeholder, not a basis" in d.reason
        assert "artifact_trained_on_basis" in d.reason
        assert d.prod_ic is None

    def test_the_discriminating_window_is_actually_exercised(self):
        """The earlier tests all used 0.060, which clears BOTH bars.

        A candidate at 0.060 promotes whether the gate uses the artifact
        (0.0474) or the recipe (0.0563), so those tests could not tell the two
        apart — they passed for a reason unrelated to what they claimed. The
        window where the choice MATTERS is [0.04503, 0.05348): above the
        artifact ratio bar, below the recipe's.
        """
        window = 0.050
        assert 0.0474 < window < 0.0563, "precondition: between the two bars"
        clean = _meta(0.0474)  # trainer-shaped: provenance present and current
        assert decide(_meta(window), clean).promote, "artifact bar admits it"
        with_recipe = _meta(0.0474)
        with_recipe["metrics"]["gate_bar_rank_ic"] = 0.0563
        with_recipe["metrics"]["gate_bar_rank_ic_ir"] = _IR
        with_recipe["metrics"]["gate_bar_basis"] = _BASIS
        with_recipe["metrics"]["gate_bar_val_years"] = _VAL_YEARS
        with_recipe["metrics"].update(_BAR_SPLIT_GEOMETRY)
        d = decide(_meta(window), with_recipe)
        assert not d.promote, "the RECIPE bar rejects the same candidate"
        # ...on the IC ratio, not on a missing IR or geometry field.
        assert d.ratio is not None and d.ratio < PROMOTE_RATIO

    def test_an_artifact_trained_and_scored_alike_is_not_handicapped(self):
        d = decide(
            _meta(0.060),
            {
                "metrics": {
                    "rank_ic": 0.0474,
                    "rank_ic_ir": _IR,
                    "basis": _BASIS,
                    "artifact_trained_on_basis": _BASIS,
                    "artifact_scored_on_basis": _BASIS,
                },
                "val_years": _VAL_YEARS,
                **_SPLIT_GEOMETRY,
            },
        )
        assert d.promote
        assert d.prod_ic == pytest.approx(0.0474)

    def test_a_present_recipe_bar_still_wins(self):
        """The handicap check must not disturb the normal path."""
        prod = dict(
            self._HANDICAPPED,
            gate_bar_rank_ic=0.0563,
            gate_bar_rank_ic_ir=_IR,
            gate_bar_basis=_BASIS,
            gate_bar_val_years=_VAL_YEARS,
            **_BAR_SPLIT_GEOMETRY,
        )
        d = decide(_meta(0.060), {"metrics": prod})
        assert d.promote
        assert d.prod_ic == pytest.approx(0.0563), "gates on the RECIPE, not the artifact"

    def test_the_shipped_v7_metadata_is_the_handicapped_shape(self):
        """Not a hypothetical: this is what the real incumbent records.

        If v7's `gate_bar_rank_ic` were ever dropped, the gate would now refuse
        rather than quietly compare against the depressed 0.0474.
        """
        from pathlib import Path

        repo = Path(__file__).resolve().parents[3]
        m = json.loads((repo / "models/equities_v7/metadata.json").read_text())["metrics"]
        assert m["artifact_trained_on_basis"] != m["artifact_scored_on_basis"]
        stripped = {k: v for k, v in m.items() if k != "gate_bar_rank_ic"}
        d = decide(_meta(0.060), {"metrics": stripped})
        assert not d.promote
        # Pin the SPECIFIC refusal: "not promoted" alone would be satisfied by
        # any unrelated rejection, so a future refactor could green this for the
        # wrong reason.
        assert "HANDICAPPED" in d.reason
        assert d.prod_ic is None


class TestTheHandicapCheckHasAProducer:
    """The consumer above is only alive if something WRITES the fields.

    When the handicap check was first added, `artifact_trained_on_basis` and
    `artifact_scored_on_basis` existed in exactly ONE file — v7's metadata,
    hand-written during the ADR-028 rebaseline. Nothing produced them. So for
    every future model the fields would be absent, the handicap unprovable, and
    the fallback taken: a check that could only ever fire for one artifact,
    frozen in the state it was written for.

    That is the repo's own dead-on-arrival shape, and it was found by asking who
    writes the field rather than by testing the reader.
    """

    def test_the_trainer_stamps_both_handicap_fields(self, tmp_path):
        """Asserted on the metadata the trainer WRITES, not on its source text.

        This searched trainer.py for the two key names, which a comment
        mentioning them satisfies — so it could have gone on passing after the
        stamping itself was deleted, which is the failure mode the class
        docstring above is about. The real `metadata.json` is cheap to produce.
        """
        m = _write_trainer_metadata(tmp_path)["metrics"]
        assert m["artifact_trained_on_basis"] == _BASIS, "the consumer is inert without this"
        assert m["artifact_scored_on_basis"] == _BASIS

    def test_what_the_trainer_writes_is_accepted_by_the_gate_as_a_bar(self, tmp_path):
        """Producer and consumer, joined on real serialized output.

        A freshly fit book has no `gate_bar_rank_ic` (that is hand-recorded at a
        rebaseline), so it can only be a bar via the provenance fallback — which
        is the whole reason the trainer stamps the two fields.

        `split_algorithm`, `expanding_window` and `purge_embargo_days_effective`
        are SET-DEFAULTED, not overwritten: at this base the trainer stamps none
        of them (the sibling window-purge PR #2564 adds them), so the defaults
        stand in for the stamps that PR will write. Once it lands, the trainer's
        own values are used, and a default-config run that stamps anything other
        than `_SPLIT` / `False` / 353 goes red here — a coordination tripwire.
        What the gate does with the artifact as it is written TODAY is
        `TestTheFingerprintHasAProducer.test_a_trainer_artifact_without_split_algorithm_is_refused`.
        """
        prod = _write_trainer_metadata(tmp_path)
        for field in _PENDING_GEOMETRY:
            prod.setdefault(field, _SPLIT_GEOMETRY[field])
        d = decide(_meta(0.060), prod)
        assert d.promote, d.reason
        assert d.prod_ic == pytest.approx(0.0563)
        # the artifact stands in for the recipe on ALL OF IT: IC, IR and geometry
        assert d.prod_ir == pytest.approx(_IR)
        assert d.bar_val_years == _VAL_YEARS
        assert d.split_geometry == tuple(_SPLIT_GEOMETRY.items())

    def test_a_freshly_stamped_model_is_provably_NOT_handicapped(self):
        """Positive evidence, not merely absent evidence.

        A model that fits and scores on the same basis is not handicapped, and
        saying so lets the gate fall back on RECORDED grounds rather than on the
        silence the first version relied on.
        """
        from sibyl.domains.equities.trainer import SAMPLING_BASIS

        fresh = {
            "metrics": {
                "rank_ic": 0.0474,
                "rank_ic_ir": _IR,
                "basis": SAMPLING_BASIS,
                "artifact_trained_on_basis": SAMPLING_BASIS,
                "artifact_scored_on_basis": SAMPLING_BASIS,
            },
            "val_years": _VAL_YEARS,
            **_SPLIT_GEOMETRY,
        }
        d = decide(_meta(0.060), fresh)
        assert d.promote
        assert d.prod_ic == pytest.approx(0.0474)


class TestTheFifthFailOpenShape:
    """A sentinel wearing the provenance the gate asks for.

    The provenance checks are all EQUALITIES — present, equal to each other,
    equal to `basis`. So `basis == trained == scored == "unknown"` satisfies
    every one of them and the depressed artifact becomes the bar. Internal
    consistency is not validity.

    THE NUMBERING, since it reads like a typo: a panel found FOUR fail-open
    shapes in one round, the cure for those four was tested only on EQUALITY,
    and a sentinel matches itself — so a FIFTH shape survived into the next
    round. "The fifth shape of the four" is literal, and `decide()`'s comment
    enumerates the same five.

    A sixth round then found this fifth shape still open on the OTHER branch:
    everything below reaches `_artifact_unusable_as_bar`, which `decide()` calls
    only when there is no recipe bar. `TestTheExplicitBarPathValidatesLabelsToo`
    covers the branch v7 actually takes.
    """

    @staticmethod
    def _all(basis: str, ic: float = 0.0474) -> dict:
        return {
            "metrics": {
                "rank_ic": ic,
                "rank_ic_ir": _IR,
                "basis": basis,
                "artifact_trained_on_basis": basis,
                "artifact_scored_on_basis": basis,
            },
            "val_years": _VAL_YEARS,
            **_SPLIT_GEOMETRY,
        }

    @pytest.mark.parametrize(
        ("sentinel", "expected"),
        [
            # The denylist layer: a named placeholder, refused as a placeholder.
            ("unknown", "is a placeholder, not a basis"),
            ("n/a", "is a placeholder, not a basis"),
            ("  UNKNOWN  ", "is a placeholder, not a basis"),  # stripped, case-folded
            ("null", "is a placeholder, not a basis"),
            # The allowlist backstop: labels NO denylist would ever enumerate.
            # These are the reason the denylist cannot be the safety net.
            ("TBD", "not the current basis"),
            ("legacy", "not the current basis"),
        ],
    )
    def test_a_self_consistent_unrecognised_basis_is_refused(
        self, sentinel: str, expected: str
    ) -> None:
        d = decide(self._all(sentinel, 0.060), self._all(sentinel))
        assert not d.promote
        assert expected in d.reason
        assert d.prod_ic is None

    @pytest.mark.parametrize("basis", [123, 1.5, ["shared_calendar_cross_section"]])
    def test_a_NON_STRING_basis_matching_itself_is_refused(self, basis: object) -> None:
        """`123 == 123` passes every equality too. A label has to be text.

        Both sides carry the same non-string value on purpose: a mismatch is
        caught a gate earlier, so this is the only way to reach the provenance
        checks with a label that is not text.
        """
        d = decide(self._all(basis, 0.060), self._all(basis))  # type: ignore[arg-type]
        assert not d.promote
        assert "is not a string" in d.reason
        assert d.prod_ic is None

    def test_the_helper_is_closed_on_its_OWN_inputs(self) -> None:
        """It must not depend on `decide()`'s earlier basis gate staying put.

        `decide()` refuses an absent basis before this helper ever runs, so the
        helper's own handling of one is invisible from the outside — exactly the
        arrangement where a later refactor moves the outer gate and re-opens a
        shape nothing tests. Called directly for that reason. It asserts the
        OUTCOME, not which internal branch produces it: today more than one does,
        and pinning a reason here would just re-encode the current ordering.
        """
        from sibyl.autopilot.equities_gate import _artifact_unusable_as_bar

        assert _artifact_unusable_as_bar(
            {"rank_ic": 0.0474, "artifact_trained_on_basis": None, "artifact_scored_on_basis": None}
        )
        assert _artifact_unusable_as_bar(
            {
                "rank_ic": 0.0474,
                "basis": None,
                "artifact_trained_on_basis": _BASIS,
                "artifact_scored_on_basis": _BASIS,
            }
        )
        # and the clean shape still returns "" — the check is not vacuous
        assert not _artifact_unusable_as_bar(
            {
                "rank_ic": 0.0474,
                "basis": _BASIS,
                "artifact_trained_on_basis": _BASIS,
                "artifact_scored_on_basis": _BASIS,
            }
        )

    def test_the_real_basis_still_falls_back(self) -> None:
        """The narrowing must not break the population it exists to serve."""
        d = decide(self._all(_BASIS, 0.060), self._all(_BASIS))
        assert d.promote
        assert d.prod_ic == pytest.approx(0.0474)


class TestTheCandidateSideIsValidatedToo:
    """`prod_ic` had the ladder; `new_ic` had nothing.

    So `inf` promoted with ratio=inf, and a string raised a TypeError out of
    `decide()`. Same defect class as the incumbent side, other operand — an
    instrumentation failure becoming a trading decision.
    """

    @staticmethod
    def _prod() -> dict:
        return {
            "metrics": {
                "rank_ic": 0.0474,
                "rank_ic_ir": _IR,
                "basis": _BASIS,
                "artifact_trained_on_basis": _BASIS,
                "artifact_scored_on_basis": _BASIS,
            },
            "val_years": _VAL_YEARS,
            **_SPLIT_GEOMETRY,
        }

    @pytest.mark.parametrize(
        "bad,why",
        [
            (float("inf"), "would promote with ratio=inf"),
            (float("nan"), "every comparison against NaN is false"),
            ("abc", "raised TypeError out of decide()"),
            (True, "bool is an int subclass"),
            (5.0, "outside [-1, 1] — not a rank correlation"),
        ],
    )
    def test_an_invalid_candidate_ic_refuses(self, bad: object, why: str) -> None:
        d = decide({"metrics": {"rank_ic": bad, "basis": _BASIS}}, self._prod())
        assert not d.promote, why
        assert "candidate rank_ic is not a measurement" in d.reason

    def test_a_valid_candidate_still_promotes(self) -> None:
        assert decide(_meta(0.060, provenance=False), self._prod()).promote

    def test_a_negative_candidate_is_a_measurement_not_an_error(self) -> None:
        """-0.05 is a real (bad) reading; it must be compared, not refused."""
        d = decide(_meta(-0.05, provenance=False), self._prod())
        assert "not a measurement" not in d.reason
        assert not d.promote
        assert d.ratio is not None and d.ratio < 0, "it was COMPARED, not refused"


class TestBothOperandsShareOneValidator:
    """Two ladders drift; the drift IS the defect.

    The incumbent side was hardened first, with its own inline checks, and the
    candidate side was left bare — so the SAME value was refused on one side and
    promoted on the other. Hardening the candidate with a second copy would have
    reproduced the arrangement that caused it. These tests assert the symmetry
    directly, so a future one-sided edit fails here rather than in a retrain.
    """

    #: Values that must be REFUSED as a measurement wherever they appear.
    #:
    #: `False` USED to be excluded here alongside `None`, because `_rank_ic`'s
    #: `or` chain collapsed both to 0.0 and that is the separately-tested
    #: "nothing to divide by" refusal rather than a malformed number. `_rank_ic`
    #: now resolves the first PRESENT, non-None field, so a stored `False` is a
    #: recorded value that reaches `_invalid_ic_reason` and is refused as "a
    #: boolean is not a measurement" — it belongs in this list.
    #:
    #: `None` is still deliberately absent, and for a reason that did not change:
    #: an unpopulated JSON field IS absence, so it resolves to 0.0 and refuses
    #: via the zero-divisor branch. The no-raise sweep below still covers it.
    _BAD = [float("inf"), float("-inf"), float("nan"), "abc", True, False, 5.0, -5.0]

    @staticmethod
    def _clean(ic: object) -> dict:
        return {
            "metrics": {
                "rank_ic": ic,
                "basis": _BASIS,
                "artifact_trained_on_basis": _BASIS,
                "artifact_scored_on_basis": _BASIS,
            }
        }

    @pytest.mark.parametrize("bad", _BAD)
    def test_the_same_bad_value_is_refused_on_EITHER_side(self, bad: object) -> None:
        as_candidate = decide(self._clean(bad), self._clean(0.0474))
        as_incumbent = decide(self._clean(0.060), self._clean(bad))
        assert not as_candidate.promote, f"{bad!r} promoted as the candidate"
        assert not as_incumbent.promote, f"{bad!r} promoted as the incumbent"
        assert as_candidate.ratio is None and as_incumbent.ratio is None
        assert "not a measurement" in as_candidate.reason
        assert "not a measurement" in as_incumbent.reason

    @pytest.mark.parametrize("bad", _BAD)
    def test_an_invalid_incumbent_gate_BAR_is_refused_too(self, bad: object) -> None:
        """The bar is the third place a number enters the division.

        `False` is in `_BAD` for a reason that lives here: a JSON `false` is an
        `int` subclass worth 0.0, so without the bool check it would counterfeit
        the explicit zero bar the gate honours as a real claim.

        The REASON is pinned, not just `not promote`. `not promote` alone is
        satisfied by any of the eight other refusals in `decide()` — a basis
        check, the zero-divisor branch — so this would stay green with the
        shared validator deleted from the bar operand entirely.
        """
        prod = self._clean(0.0474)
        prod["metrics"]["gate_bar_rank_ic"] = bad
        prod["metrics"]["gate_bar_basis"] = _BASIS
        d = decide(self._clean(0.060), prod)
        assert not d.promote, f"gate_bar_rank_ic={bad!r} was divided by"
        assert d.ratio is None
        assert "incumbent bar is not a measurement" in d.reason

    def test_a_NEGATIVE_artifact_bar_is_refused_on_the_FALLBACK_branch_too(self) -> None:
        """The sign check is pinned only where the bar is an explicit `gate_bar_rank_ic`.

        `TestGateOnRecipeReportArtifact` covers a negative RECIPE bar. Nothing
        covered a negative bar arriving the other way — a freshly-stamped
        incumbent whose own `rank_ic` is negative, which `decide()` divides by
        when there is no recipe bar. -0.06 / -0.05 = 1.2, clearing 0.95 and
        promoting a MORE anti-predictive model, and `-0.05` is a legitimate
        measurement so `_invalid_ic_reason` passes it through untouched.
        """
        d = decide(self._clean(-0.06), self._clean(-0.05))
        assert not d.promote, "a negative artifact bar inverted the comparison"
        assert "NEGATIVE" in d.reason
        assert d.ratio is None, "it must refuse BEFORE dividing"

    def test_decide_NEVER_raises_on_a_malformed_number(self) -> None:
        """`decide()` returning a decision is the contract `main()` depends on.

        A string `rank_ic` used to raise TypeError straight out of `decide()`.
        `main()` does catch it — it prints `could not read metadata (TypeError:
        ...)` and REJECTs, so the shell's grep still found a line — but the
        message blames the file read, which parsed perfectly. A caller that is
        not `main()` gets the exception.

        `[0.1]` and `{"ic": 0.1}` are here because `[]` and `{}` were not enough:
        both are FALSY, so under `_rank_ic`'s old `or` chain they resolved to 0.0
        and never reached the validator ladder at all — this sweep passed without
        ever exercising the branch it names. `_rank_ic` resolves on PRESENCE now,
        so the empty containers do reach it, but a truthy one is what makes that
        independent of the resolution rule rather than contingent on it.
        """
        for bad in [*self._BAD, None, [], {}, [0.1], {"ic": 0.1}, "0.05"]:
            assert isinstance(decide(self._clean(bad), self._clean(0.0474)).promote, bool)
            assert isinstance(decide(self._clean(0.060), self._clean(bad)).promote, bool)


class TestMissingProvenanceRefusesEvenWithAGoodBasis:
    """The `provenance=False` fixture shape, which nothing exercised.

    Changing `_meta()` to stamp provenance by default meant every pre-existing
    test now SUPPLIES the positive evidence — so if the whole check were
    deleted, the old suite would still pass. The parameter existed to model the
    un-stamped shape and had no user; this is it.
    """

    def test_an_incumbent_without_provenance_cannot_be_a_bar(self):
        d = decide(_meta(0.060), _meta(0.0474, provenance=False))
        assert not d.promote
        assert "provenance is unknown" in d.reason
        assert d.prod_ic is None

    def test_the_same_incumbent_WITH_provenance_falls_back(self):
        """The pair that shows the check is doing the work."""
        assert decide(_meta(0.060), _meta(0.0474)).promote


class TestTheProducerCanExpressAHandicap:
    """The trainer stamped both fields from ONE constant.

    So the `trained_on != scored_on` branch was unreachable for any
    trainer-produced book, and a future change that scores on a different basis
    than it fits would keep asserting "clean" while the gate accepted a
    handicapped artifact — metadata that no longer describes reality, which is
    the failure the gate exists to prevent.
    """

    def test_the_two_bases_are_named_separately(self):
        from sibyl.domains.equities import trainer

        assert hasattr(trainer, "TRAINING_BASIS")
        assert hasattr(trainer, "SCORING_BASIS")
        assert trainer.TRAINING_BASIS == trainer.SCORING_BASIS, "equal today"

    def test_the_TRAINED_stamp_reads_TRAINING_BASIS(self, tmp_path, monkeypatch):
        """Behavioural, not a substring search over the source.

        `'"artifact_trained_on_basis": TRAINING_BASIS' in src` is satisfied by a
        COMMENT containing that text, so it would keep passing after the stamp
        was rewired. Moving ONE constant and reading the written metadata back
        proves the field is bound to its own name — which is the entire reason
        two names exist. If both still came from `SAMPLING_BASIS` the second
        assertion fails.

        Written out rather than parametrized over the attribute NAME on purpose:
        a variable target defeats `scripts/check_test_api_drift.py`, whose whole
        job is to catch a patch aimed at an attribute that no longer exists.
        """
        from sibyl.domains.equities import trainer

        monkeypatch.setattr(trainer, "TRAINING_BASIS", "moved_for_the_test")
        m = _write_trainer_metadata(tmp_path)["metrics"]
        assert m["artifact_trained_on_basis"] == "moved_for_the_test"
        assert m["artifact_scored_on_basis"] == _BASIS, "the two are not independently wired"
        assert m["basis"] == _BASIS, "the comparison basis must not move with it"

    def test_the_SCORED_stamp_reads_SCORING_BASIS(self, tmp_path, monkeypatch):
        """The mirror of the above; see it for why neither is parametrized."""
        from sibyl.domains.equities import trainer

        monkeypatch.setattr(trainer, "SCORING_BASIS", "moved_for_the_test")
        m = _write_trainer_metadata(tmp_path)["metrics"]
        assert m["artifact_scored_on_basis"] == "moved_for_the_test"
        assert m["artifact_trained_on_basis"] == _BASIS, "the two are not independently wired"
        assert m["basis"] == _BASIS, "the comparison basis must not move with it"

    def test_a_fit_score_SPLIT_becomes_VISIBLE_to_the_gate(self, tmp_path, monkeypatch):
        """The point of splitting the constant, asserted end to end.

        While both fields were stamped from ONE constant the `trained_on !=
        scored_on` branch was structurally unreachable for every trainer-made
        book, so metadata would keep asserting "clean" straight through a change
        that scores on a different basis than it fits. One constant moves; the
        gate must refuse the artifact as a bar.
        """
        from sibyl.domains.equities import trainer

        monkeypatch.setattr(trainer, "SCORING_BASIS", "some_other_basis")
        prod = _write_trainer_metadata(tmp_path)
        d = decide(_meta(0.060), prod)
        assert not d.promote
        assert "HANDICAPPED" in d.reason
        assert d.prod_ic is None


class TestTheExplicitBarPathValidatesLabelsToo:
    """The basis hardening guarded the FALLBACK branch. v7 takes the other one.

    Every sentinel/denylist/allowlist check landed inside
    `_artifact_unusable_as_bar`, and `decide()` calls that ONLY when
    `gate_bar_rank_ic` is absent. When a recipe bar IS present — the shape the
    real production incumbent is in — the only basis checks were equalities:
    `new != prod` and `gate_bar_basis != new`. A placeholder that matches
    everywhere satisfies all of them, so the fifth fail-open shape was still
    open on the one branch that decides live promotions:

        decide(meta(0.060, "unknown"),
               meta(0.0474, "unknown", gate_bar_rank_ic=0.0563,
                    gate_bar_basis="unknown"))
        -> GateDecision(promote=True, prod_ic=0.0563, ratio=1.066)

    Labels are validated centrally in `decide()` now. These tests drive the
    EXPLICIT-BAR branch specifically, because that is the one nothing covered.
    """

    @staticmethod
    def _side(basis: object, ic: float, **extra: object) -> dict:
        """Both artifact provenance fields AND the comparison basis, all matching.

        The point of the shape: internal consistency across every field the gate
        reads. A refusal here cannot come from a mismatch, because there is none.
        That includes the IR and the geometry: both sides record them, and a
        recipe bar here records its own (`gate_bar_rank_ic_ir`,
        `gate_bar_val_years`, the `gate_bar_*` split fingerprint) unless a test
        overrides them via ``extra``.
        """
        m: dict = {
            "rank_ic": ic,
            "rank_ic_ir": _IR,
            "basis": basis,
            "artifact_trained_on_basis": basis,
            "artifact_scored_on_basis": basis,
        }
        if "gate_bar_rank_ic" in extra:
            m["gate_bar_rank_ic_ir"] = _IR
            m["gate_bar_val_years"] = _VAL_YEARS
            m.update(_BAR_SPLIT_GEOMETRY)
        m.update(extra)
        return {"metrics": m, "val_years": _VAL_YEARS, **_SPLIT_GEOMETRY}

    @pytest.mark.parametrize(
        ("label", "expected"),
        [
            # The denylist layer: named placeholders, refused as placeholders.
            ("unknown", "is a placeholder, not a basis"),
            ("  UNKNOWN  ", "is a placeholder, not a basis"),
            ("n/a", "is a placeholder, not a basis"),
            # The allowlist backstop: labels no denylist would ever enumerate.
            ("legacy", "not the current basis"),
            ("TBD", "not the current basis"),
        ],
    )
    def test_a_label_that_matches_EVERYWHERE_is_still_refused(
        self, label: str, expected: str
    ) -> None:
        """All four labels agree — candidate, incumbent, bar — and it is still no.

        0.060 against a 0.0563 bar is ratio 1.066, a clean promote if the labels
        are taken at face value. The refusal has to come from the labels.
        """
        d = decide(
            self._side(label, 0.060),
            self._side(label, 0.0474, gate_bar_rank_ic=0.0563, gate_bar_basis=label),
        )
        assert not d.promote
        assert expected in d.reason
        assert d.prod_ic is None, "a refused comparison must not report a bar"
        assert d.ratio is None

    @pytest.mark.parametrize("label", [123, 1.5, ["shared_calendar_cross_section"]])
    def test_matching_NON_STRING_bases_are_refused_on_this_branch_too(self, label: object) -> None:
        """`123 == 123` satisfies every equality. A label has to be text.

        The same value on every side on purpose: a mismatch is caught earlier,
        so this is the only way to reach the bar path with a non-text label.
        """
        d = decide(
            self._side(label, 0.060),
            self._side(label, 0.0474, gate_bar_rank_ic=0.0563, gate_bar_basis=label),
        )
        assert not d.promote
        assert "is not a string" in d.reason
        assert d.prod_ic is None

    def test_a_CURRENT_gate_bar_basis_does_not_launder_foreign_artifact_bases(self) -> None:
        """The bar's label being right says nothing about the two IC labels.

        `gate_bar_basis == new_basis` was the only bar-side check, and it is not
        even reached here: the candidate and incumbent agree on a basis that is
        not the current one, which is refused on its own.
        """
        d = decide(
            self._side("legacy", 0.060),
            self._side("legacy", 0.0474, gate_bar_rank_ic=0.0563, gate_bar_basis=_BASIS),
        )
        assert not d.promote
        assert "not the current basis" in d.reason
        assert d.prod_ic is None

    def test_the_REVERSE_a_foreign_bar_against_current_artifacts_is_refused(self) -> None:
        """The mirror: both artifacts current, the BAR from another world.

        This one was always closed — it is the pre-existing `gate_bar_basis !=
        new_basis` equality — and it is pinned here so the centralised label
        validation cannot swallow it into a vaguer refusal.
        """
        d = decide(
            self._side(_BASIS, 0.060),
            self._side(_BASIS, 0.0474, gate_bar_rank_ic=0.0563, gate_bar_basis="legacy"),
        )
        assert not d.promote
        assert "GATE BAR BASIS MISMATCH" in d.reason
        assert d.prod_ic is None

    def test_a_SENTINEL_bar_basis_against_current_artifacts_names_the_placeholder(self) -> None:
        """A placeholder on the BAR alone, with both artifact labels genuine.

        The mismatch check would refuse this anyway, but with the wrong
        diagnosis. Naming the placeholder is what tells an operator the bar was
        never measured, rather than measured somewhere else.
        """
        d = decide(
            self._side(_BASIS, 0.060),
            self._side(_BASIS, 0.0474, gate_bar_rank_ic=0.0563, gate_bar_basis="unknown"),
        )
        assert not d.promote
        assert "gate_bar_basis='unknown' is a placeholder" in d.reason

    def test_an_ABSENT_bar_basis_keeps_its_OWN_more_specific_refusal(self) -> None:
        """Validity checking must not swallow the sharper diagnosis.

        A missing `gate_bar_basis` is not an invalid LABEL, it is an unrecorded
        one, and "the bar came from a different run and its basis is unrecorded"
        names the remedy. Only a label that is actually present is validated.
        """
        d = decide(
            self._side(_BASIS, 0.060),
            self._side(_BASIS, 0.0474, gate_bar_rank_ic=0.0563),
        )
        assert not d.promote
        assert "gate_bar_basis is not" in d.reason
        assert "not a string" not in d.reason

    def test_the_REAL_basis_on_the_bar_branch_still_promotes(self) -> None:
        """The narrowing must not close the branch every live retrain uses.

        Without this, "refuse everything" would pass every other test in this
        class — the unopenable-gate failure that the unclearable 0.139 bar was.
        """
        d = decide(
            self._side(_BASIS, 0.060),
            self._side(_BASIS, 0.0474, gate_bar_rank_ic=0.0563, gate_bar_basis=_BASIS),
        )
        assert d.promote, d.reason
        assert d.prod_ic == pytest.approx(0.0563), "gates on the RECIPE"

    def test_the_SHIPPED_v7_incumbent_is_unaffected(self) -> None:
        """The centralised check runs on the real production incumbent's labels.

        v7 is exactly the shape this task touches — an explicit `gate_bar_rank_ic`
        — so its metadata is fed in rather than reconstructed. The ONLY additions
        are hypothetical geometry labels (`gate_bar_val_years` and the split
        fingerprint) on a copy: as shipped, the bar records no geometry and every
        candidate is refused for that reason before any label check could be
        observed to pass.
        """
        prod = _shipped_v7(label_val_years=_VAL_YEARS, label_split_geometry=True)
        assert decide(_meta(0.060), prod).promote
        below = decide(_meta(0.050), prod)
        assert below.promote is False, "still below the recipe bar"
        assert below.ratio is not None and below.ratio < PROMOTE_RATIO


class TestARecordedZeroIsNotAnAbsentOne:
    """`_rank_ic`'s `or` chain discarded a measured 0.0 and read a stale key instead.

        _rank_ic({"metrics": {"rank_ic": 0.0, "ic": 0.4}})  ->  0.4

    Truthiness cannot distinguish "measured exactly zero skill" from "never
    recorded", and equities books carry BOTH `rank_ic` and a legacy `ic`. So a
    candidate that measured zero was promoted at ratio 7.10 on a stale field —
    a live fail-open, in both operand positions, of exactly the kind
    `resolve_gate_bar` already carries an `is not None` comment about for
    `gate_bar_rank_ic`.
    """

    @staticmethod
    def _book(metrics: dict) -> dict:
        return {
            "metrics": {
                "rank_ic_ir": _IR,
                "basis": _BASIS,
                "artifact_trained_on_basis": _BASIS,
                "artifact_scored_on_basis": _BASIS,
                **metrics,
            },
            "val_years": _VAL_YEARS,
            **_SPLIT_GEOMETRY,
        }

    def test_a_recorded_zero_wins_over_a_stale_secondary_key(self) -> None:
        from sibyl.autopilot.equities_gate import _rank_ic

        assert _rank_ic({"metrics": {"rank_ic": 0.0, "ic": 0.4}}) == 0.0

    def test_the_resolution_ORDER_is_unchanged_for_present_fields(self) -> None:
        """Presence semantics must not also re-order the lookup.

        metrics.rank_ic, then metrics.ic, then the top-level pair — and a field
        that is absent or explicitly `null` is skipped, because that is what an
        unpopulated JSON field looks like.
        """
        from sibyl.autopilot.equities_gate import _rank_ic

        assert _rank_ic({"metrics": {"rank_ic": 0.1, "ic": 0.4}}) == 0.1
        assert _rank_ic({"metrics": {"ic": 0.4}}) == 0.4
        assert _rank_ic({"metrics": {"rank_ic": None, "ic": 0.4}}) == 0.4
        assert _rank_ic({"metrics": {}, "rank_ic": 0.2}) == 0.2
        assert _rank_ic({"metrics": {}, "ic": 0.3}) == 0.3
        assert _rank_ic({"metrics": {}}) == 0.0, "nothing found is still 0.0"

    def test_an_incumbent_that_measured_ZERO_refuses_to_divide(self) -> None:
        """It must not divide by the stale 0.4 that used to be substituted.

        The zero-divisor refusal is the whole reason "nothing found" still maps
        to 0.0; a recorded zero has to reach it too.
        """
        d = decide(self._book({"rank_ic": 0.060}), self._book({"rank_ic": 0.0, "ic": 0.4}))
        assert not d.promote
        assert "refusing to divide" in d.reason
        assert d.prod_ic is None, "0.4 was used as the bar"
        assert d.ratio is None

    def test_a_candidate_that_measured_ZERO_does_not_promote_on_a_stale_ic(self) -> None:
        """The live fail-open: promote=True, new_ic=0.4, ratio=7.10.

        A model with no measurable skill promoted over a healthy incumbent
        because a field nobody had updated was more truthy than the one that was.
        """
        prod = self._book(
            {
                "rank_ic": 0.0474,
                "gate_bar_rank_ic": 0.0563,
                "gate_bar_rank_ic_ir": _IR,
                "gate_bar_basis": _BASIS,
                "gate_bar_val_years": _VAL_YEARS,
                **_BAR_SPLIT_GEOMETRY,
            }
        )
        d = decide(self._book({"rank_ic": 0.0, "ic": 0.4}), prod)
        assert not d.promote
        assert d.new_ic == pytest.approx(0.0), "the stale `ic` was read instead"
        assert d.ratio == pytest.approx(0.0)

    def test_a_stored_FALSE_is_refused_as_a_boolean_not_read_as_zero(self) -> None:
        """The `or` chain collapsed `False` to 0.0 — a quiet re-label.

        `False` is PRESENT, so it now reaches the one validator and is refused as
        "a boolean is not a measurement", which is the same treatment
        `gate_bar_rank_ic` already gave a JSON `false`. `None` is different and
        stays absence.
        """
        prod = self._book({"rank_ic": 0.0474, "gate_bar_rank_ic": 0.0563, "gate_bar_basis": _BASIS})
        d = decide(self._book({"rank_ic": False}), prod)
        assert not d.promote
        assert "a boolean is not a measurement" in d.reason

        incumbent_false = decide(self._book({"rank_ic": 0.060}), self._book({"rank_ic": False}))
        assert not incumbent_false.promote
        assert "a boolean is not a measurement" in incumbent_false.reason

    def test_an_explicit_NULL_is_still_absence(self) -> None:
        """An unpopulated JSON field is not a reading, so it still means 0.0."""
        d = decide(self._book({"rank_ic": 0.060}), self._book({"rank_ic": None}))
        assert not d.promote
        assert "refusing to divide" in d.reason


class TestTheIRBar:
    """The bar is rank IC AND rank-IC IR — the written policy is "0.0563 / IR 1.88".

    `decide()` compared only the IC. On 2026-10-12 the v7 recipe at `--val-years 3`
    (`models/challengers/equities_v7_vy3`, IC 0.05557, IR 0.9353) printed
    `PROMOTION_DECISION=PROMOTE` at IC ratio 98.70% with an IR ratio of 49.75%:
    half the bar's consistency, promoted on the one number that cleared.
    """

    def test_the_vy3_challenger_is_REJECTED_on_IR(self) -> None:
        """The incident's numbers, against the shipped bar with matching geometry.

        The geometry labels are hypothetical (on a copy) so the comparison reaches
        the ratios; as shipped the bar records none, and that refusal comes first
        (`TestValidationGeometry`). The candidate is `_VY3_STAMPED` — the real
        artifact records no `split_algorithm` and would be refused for that
        (`TestTheShippedBarAndTheFingerprint`). The IC ratio alone CLEARS — so the
        IR is the whole of the refusal, and an `and` weakened to `or` promotes here.
        """
        d = decide(_VY3_STAMPED, _shipped_v7(label_val_years=3, label_split_geometry=True))
        assert not d.promote
        assert d.ratio == pytest.approx(0.05557 / 0.0563)
        assert d.ratio >= PROMOTE_RATIO, "precondition: the IC ratio alone clears"
        assert d.ir_ratio == pytest.approx(0.9353 / 1.88)
        assert d.new_ir == pytest.approx(0.9353)
        assert d.prod_ir == pytest.approx(1.88), "the IR bar is gate_bar_rank_ic_ir"
        assert "rank_ic_ir" in d.reason
        assert "rank_ic," not in d.reason, "the IC ratio cleared; only the IR is short"

    def test_a_candidate_clearing_BOTH_ratios_with_matching_geometry_promotes(self) -> None:
        d = decide(_meta(0.060, ir=2.0), _recipe_bar())
        assert d.promote, d.reason
        assert d.reason == ""
        assert d.prod_ic == pytest.approx(0.0563)
        assert d.prod_ir == pytest.approx(_IR)
        assert d.ir_ratio == pytest.approx(2.0 / _IR)
        assert d.new_val_years == d.bar_val_years == _VAL_YEARS

    def test_IR_clears_but_IC_does_not_is_REJECTED(self) -> None:
        """The mirror of the vy3 case: neither ratio may carry the other."""
        d = decide(_meta(0.050, ir=3.0), _recipe_bar())
        assert not d.promote
        assert d.ir_ratio is not None and d.ir_ratio >= PROMOTE_RATIO
        assert d.ratio is not None and d.ratio < PROMOTE_RATIO
        assert "rank_ic" in d.reason and "rank_ic_ir" not in d.reason

    def test_both_short_names_both(self) -> None:
        d = decide(_meta(0.040, ir=1.0), _recipe_bar())
        assert not d.promote
        assert "rank_ic, rank_ic_ir" in d.reason

    def test_a_RECIPE_bar_with_no_IR_is_REJECTED_naming_the_field(self) -> None:
        """No IR recorded means the bar is half a bar; promoting on IC alone is the
        defect. The shipped v7 shape with the field removed, and a minimal one."""
        stripped = _shipped_v7(label_val_years=_VAL_YEARS, label_split_geometry=True)
        del stripped["metrics"]["gate_bar_rank_ic_ir"]
        for prod in (stripped, _recipe_bar(bar_ir=None)):
            d = decide(_meta(0.070, ir=3.0), prod)
            assert not d.promote
            assert "metrics.gate_bar_rank_ic_ir is absent" in d.reason
            assert d.ratio is None, "it must refuse BEFORE dividing"

    def test_an_explicit_NULL_bar_IR_is_absence(self) -> None:
        d = decide(_meta(0.070, ir=3.0), _recipe_bar(bar_ir=None, gate_bar_rank_ic_ir=None))
        assert not d.promote
        assert "metrics.gate_bar_rank_ic_ir is absent" in d.reason

    def test_an_ARTIFACT_bar_with_no_IR_is_REJECTED_naming_ITS_field(self) -> None:
        """On the fallback branch the artifact stands in for the recipe, on IR too."""
        d = decide(_meta(0.070, ir=3.0), _meta(0.0474, ir=None))
        assert not d.promote
        assert "metrics.rank_ic_ir is absent" in d.reason
        assert d.ratio is None

    def test_the_ARTIFACT_IR_is_the_bar_on_the_fallback_branch(self) -> None:
        d = decide(_meta(0.060, ir=1.0), _meta(0.0474, ir=2.0))
        assert not d.promote
        assert d.prod_ir == pytest.approx(2.0)
        assert d.ir_ratio == pytest.approx(0.5)

    @pytest.mark.parametrize(
        "bad",
        [float("nan"), float("inf"), float("-inf"), True, False, "1.88", [1.88]],
    )
    def test_an_invalid_BAR_IR_is_refused(self, bad: object) -> None:
        d = decide(_meta(0.070, ir=3.0), _recipe_bar(bar_ir=bad))
        assert not d.promote, f"gate_bar_rank_ic_ir={bad!r} was divided by"
        assert "incumbent IR bar is not a measurement" in d.reason
        assert d.ratio is None

    @pytest.mark.parametrize(
        ("bar_ir", "expected"),
        [(0.0, "refusing to divide"), (0, "refusing to divide"), (-1.88, "NEGATIVE")],
    )
    def test_a_NON_POSITIVE_bar_IR_is_refused(self, bar_ir: float, expected: str) -> None:
        """As for the IC bar: zero has nothing to divide by, and a negative bar
        inverts `ir_ratio >= PROMOTE_RATIO` (-2.0 / -1.88 = 1.06 would promote)."""
        d = decide(_meta(0.070, ir=-2.0), _recipe_bar(bar_ir=bar_ir))
        assert not d.promote
        assert expected in d.reason
        assert "rank_ic_ir" in d.reason
        assert d.ratio is None, "it must refuse BEFORE dividing"

    def test_a_NEGATIVE_artifact_IR_bar_is_refused_on_the_fallback_branch(self) -> None:
        d = decide(_meta(0.060, ir=-2.0), _meta(0.0474, ir=-1.0))
        assert not d.promote
        assert "NEGATIVE" in d.reason
        assert d.ratio is None

    @pytest.mark.parametrize(
        "bad",
        [float("nan"), float("inf"), True, False, "0.9353", {"ir": 0.9}],
    )
    def test_an_invalid_CANDIDATE_IR_is_refused(self, bad: object) -> None:
        d = decide(_meta(0.070, ir=bad), _recipe_bar())
        assert not d.promote
        assert "candidate rank_ic_ir is not a measurement" in d.reason
        assert d.ratio is None

    @pytest.mark.parametrize("how", ["missing", "null"])
    def test_a_candidate_with_NO_IR_is_refused(self, how: str) -> None:
        cand = _meta(0.070, ir=None)
        if how == "null":
            cand["metrics"]["rank_ic_ir"] = None
        d = decide(cand, _recipe_bar())
        assert not d.promote
        assert "candidate metrics.rank_ic_ir is absent" in d.reason
        assert d.ratio is None

    def test_a_NEGATIVE_candidate_IR_is_a_measurement_not_an_error(self) -> None:
        """A negative IR is a real (bad) reading — compared, and short of the bar."""
        d = decide(_meta(0.070, ir=-0.5), _recipe_bar())
        assert not d.promote
        assert "not a measurement" not in d.reason
        assert d.ir_ratio is not None and d.ir_ratio < 0

    def test_an_IR_is_not_held_to_the_IC_range(self) -> None:
        """An IR is a mean over a std, not a correlation: the bar itself is 1.88.

        The IC ladder's [-1, 1] check must not be applied to it, on either side.
        """
        d = decide(_meta(0.070, ir=4.0), _recipe_bar(bar_ir=3.5))
        assert d.promote, d.reason


class TestBothBoundsArePinnedFromBothSides:
    """`>=` at exactly PROMOTE_RATIO promotes; one ULP below rejects — per ratio.

    `bar * PROMOTE_RATIO / bar` is exactly PROMOTE_RATIO for these bars (checked:
    0.0563, 0.0474, 1.88, 2.0), and `math.nextafter` toward zero is the largest
    float strictly below it. A `>=` mutated to `>` dies on the first case; a
    threshold nudged down dies on the second.
    """

    @pytest.mark.parametrize("bar_ir", [1.88, 2.0])
    def test_IR_exactly_at_the_ratio_promotes(self, bar_ir: float) -> None:
        d = decide(_meta(0.0563, ir=bar_ir * PROMOTE_RATIO), _recipe_bar(bar_ir=bar_ir))
        assert d.ir_ratio == PROMOTE_RATIO
        assert d.promote, d.reason

    @pytest.mark.parametrize("bar_ir", [1.88, 2.0])
    def test_IR_one_ulp_below_the_ratio_rejects(self, bar_ir: float) -> None:
        import math

        new_ir = math.nextafter(bar_ir * PROMOTE_RATIO, 0.0)
        d = decide(_meta(0.0563, ir=new_ir), _recipe_bar(bar_ir=bar_ir))
        assert d.ir_ratio is not None and d.ir_ratio < PROMOTE_RATIO
        assert not d.promote
        assert "rank_ic_ir" in d.reason

    def test_IC_exactly_at_the_ratio_promotes(self) -> None:
        d = decide(_meta(0.0563 * PROMOTE_RATIO), _recipe_bar())
        assert d.ratio == PROMOTE_RATIO
        assert d.promote, d.reason

    def test_IC_one_ulp_below_the_ratio_rejects(self) -> None:
        import math

        d = decide(_meta(math.nextafter(0.0563 * PROMOTE_RATIO, 0.0)), _recipe_bar())
        assert d.ratio is not None and d.ratio < PROMOTE_RATIO
        assert not d.promote

    def test_the_fallback_branch_has_the_same_IR_bound(self) -> None:
        import math

        at = decide(_meta(0.0474, ir=1.88 * PROMOTE_RATIO), _meta(0.0474, ir=1.88))
        below = decide(
            _meta(0.0474, ir=math.nextafter(1.88 * PROMOTE_RATIO, 0.0)), _meta(0.0474, ir=1.88)
        )
        assert at.promote, at.reason
        assert not below.promote


class TestValidationGeometry:
    """An IC/IR ratio is like-for-like only under the same validation window.

    `--val-years` moves the training and validation windows, so the recipe bar
    measured under one window is not the bar for a candidate trained under
    another. The bar's geometry is `metrics.gate_bar_val_years`; the candidate's
    is its top-level `val_years` (`trainer.py` stamps it from the config). The
    incumbent's own top-level `val_years` is the deployed ARTIFACT's, never the
    recipe bar's.
    """

    def test_the_SHIPPED_bar_records_no_geometry_so_vy3_is_REJECTED(self) -> None:
        """What Saturday's weekly unit will print until the bar is re-measured."""
        d = decide(_VY3, _shipped_v7())
        assert not d.promote
        assert "the bar records no validation geometry" in d.reason
        assert "gate_bar_val_years" in d.reason
        assert "--val-years (3)" in d.reason, "the remedy names the candidate's window"
        assert d.ratio is None, "it must refuse BEFORE dividing"

    def test_the_shipped_bar_genuinely_records_no_geometry(self) -> None:
        """A tripwire on the repo file: when the bar IS re-measured and labelled,
        this goes red and the test above has to be revisited deliberately."""
        m = _shipped_v7()["metrics"]
        assert "gate_bar_val_years" not in m
        assert m["gate_bar_rank_ic_ir"] == pytest.approx(1.88)

    def test_the_ARTIFACTS_val_years_is_not_read_as_the_bars(self) -> None:
        """`_recipe_bar` records top-level `val_years: 1` (v7's artifact) and no
        bar geometry. A candidate at val_years 1 must still be refused."""
        d = decide(_meta(0.070, ir=3.0, val_years=1), _recipe_bar(bar_val_years=None))
        assert not d.promote
        assert "the bar records no validation geometry" in d.reason

    def test_a_labelled_bar_is_read_from_gate_bar_val_years(self) -> None:
        """...and the same artifact `val_years: 1` does not block a val_years-3 match."""
        d = decide(_meta(0.070, ir=3.0, val_years=3), _recipe_bar(bar_val_years=3))
        assert d.promote, d.reason
        assert d.bar_val_years == 3

    @pytest.mark.parametrize("how", ["missing", "null"])
    def test_a_candidate_with_NO_geometry_is_refused(self, how: str) -> None:
        cand = _meta(0.070, ir=3.0, val_years=None)
        if how == "null":
            cand["val_years"] = None
        d = decide(cand, _recipe_bar())
        assert not d.promote
        assert "the candidate records no validation geometry" in d.reason
        assert d.ratio is None

    @pytest.mark.parametrize("candidate_vy", [2, 4, 1])
    def test_a_DIFFERENT_geometry_is_refused_naming_both(self, candidate_vy: int) -> None:
        """Both directions around the bar's 3, and v7's artifact value 1."""
        d = decide(_meta(0.070, ir=3.0, val_years=candidate_vy), _recipe_bar(bar_val_years=3))
        assert not d.promote
        assert "VALIDATION GEOMETRY MISMATCH" in d.reason
        assert "gate_bar_val_years=3" in d.reason
        assert f"candidate val_years={candidate_vy}" in d.reason
        assert d.ratio is None

    @pytest.mark.parametrize("bad", [True, False, "3", 3.0, 0, -3, [3]])
    def test_an_invalid_geometry_is_refused_on_EITHER_side(self, bad: object) -> None:
        """A label has to be a positive whole number of years.

        `True == 1` and `3.0 == 3` in Python, so an equality alone would accept a
        boolean or a float as a match; `0`/negative are not windows.
        """
        as_bar = decide(_meta(0.070, ir=3.0), _recipe_bar(bar_val_years=bad))
        as_candidate = decide(_meta(0.070, ir=3.0, val_years=bad), _recipe_bar())
        for d in (as_bar, as_candidate):
            assert not d.promote
            assert "is not a validation geometry" in d.reason
            assert d.ratio is None

    def test_the_FALLBACK_bar_geometry_is_the_artifacts_own(self) -> None:
        """When the artifact stands in for the recipe, it does so on geometry too:
        the trainer stamped `val_years` for the run that measured its rank_ic."""
        same = decide(_meta(0.060, val_years=1), _meta(0.0474, val_years=1))
        assert same.promote, same.reason
        assert same.bar_val_years == 1
        other = decide(_meta(0.060, val_years=3), _meta(0.0474, val_years=1))
        assert not other.promote
        assert "VALIDATION GEOMETRY MISMATCH" in other.reason
        assert "bar val_years=1" in other.reason

    def test_a_FALLBACK_bar_with_no_geometry_is_refused(self) -> None:
        d = decide(_meta(0.060), _meta(0.0474, val_years=None))
        assert not d.promote
        assert "the bar records no validation geometry" in d.reason

    @pytest.mark.parametrize(
        "stray",
        [
            {"gate_bar_rank_ic_ir": 1.88},
            {"gate_bar_val_years": 3},
            # #2542 round 1 (DeepSeek): a lone basis or source label PROMOTEd on the
            # artifact (0.060/2.0 over 0.0474/1.88, ratio 126.58%).
            {"gate_bar_basis": "per_ticker_phase"},
            {"gate_bar_source": "v7 recipe retrained on shared_calendar_cross_section"},
        ],
    )
    def test_a_HALF_RECORDED_recipe_bar_is_not_silently_ignored(self, stray: dict) -> None:
        """Any recipe-bar field recorded while the bar's IC is absent.

        The fallback would otherwise compare on the artifact and quietly drop the
        recipe fields — a bar label nobody can tell was ignored. A stored null
        stays absence, as everywhere else in the gate.
        """
        prod = _meta(0.0474)
        prod["metrics"].update(stray)
        d = decide(_meta(0.060, ir=2.0), prod)
        assert not d.promote
        assert "half-recorded" in d.reason
        assert next(iter(stray)) in d.reason
        assert d.ratio is None

    def test_a_null_recipe_field_is_absence_and_the_fallback_still_promotes(self) -> None:
        """CONTROL: the half-recorded refusal keys on a VALUE, not on a key's presence."""
        prod = _meta(0.0474)
        prod["metrics"].update(
            {"gate_bar_basis": None, "gate_bar_source": None, "gate_bar_rank_ic_ir": None}
        )
        d = decide(_meta(0.060, ir=2.0), prod)
        assert d.promote, d.reason


class TestAnIntegerTooLargeForAFloatIsRefused:
    """`float(10**400)` raises OverflowError (#2542 round 1). JSON parses a long
    integer literal to an `int`, so `decide()` raised instead of refusing; the CLI
    still printed REJECT through `main()`'s catch-all, a library caller did not."""

    @pytest.mark.parametrize("field", ["rank_ic", "rank_ic_ir"])
    def test_a_huge_candidate_reading_is_refused_not_raised(self, field: str) -> None:
        new = _meta(0.060, ir=2.0)
        new["metrics"][field] = 10**400
        d = decide(new, _recipe_bar())
        assert not d.promote
        assert "not finite" in d.reason
        assert d.ratio is None

    @pytest.mark.parametrize("field", ["gate_bar_rank_ic", "gate_bar_rank_ic_ir"])
    def test_a_huge_recipe_bar_is_refused_not_raised(self, field: str) -> None:
        prod = _recipe_bar()
        prod["metrics"][field] = 10**400
        d = decide(_meta(0.060, ir=2.0), prod)
        assert not d.promote
        assert "not finite" in d.reason
        assert d.ratio is None


class TestTheRenderedLineCarriesIRAndGeometry:
    """The operator reads the head line; it must say what was compared, on both axes."""

    def test_the_head_line_shows_IR_and_both_geometries(self) -> None:
        out = decide(
            _VY3_STAMPED, _shipped_v7(label_val_years=3, label_split_geometry=True)
        ).render()
        head, last = out.split("\n")
        assert last == "PROMOTION_DECISION=REJECT"
        for token in (
            "new_ic=0.0556",
            "prod_ic=0.0563",
            "ratio=98.70%",
            "new_ir=0.9353",
            "prod_ir=1.8800",
            "ir_ratio=49.75%",
            "new_val_years=3",
            "bar_val_years=3",
            f"basis={_BASIS}",
        ):
            assert token in head, f"{token!r} missing from {head!r}"
        assert "rank_ic_ir" in head, "the line says WHICH ratio fell short"

    def test_a_promote_still_renders_two_lines(self) -> None:
        out = decide(_meta(0.060, ir=2.0), _recipe_bar()).render()
        assert out.count("\n") == 1
        assert out.endswith("PROMOTION_DECISION=PROMOTE")
        assert "ir_ratio=" in out

    def test_the_CLI_on_the_real_vy3_and_v7_files_REJECTS(self, tmp_path, capsys) -> None:
        """The shim, on the incident's candidate and the shipped incumbent, as files."""
        new = tmp_path / "vy3.json"
        new.write_text(json.dumps(_VY3))
        prod = tmp_path / "v7.json"
        prod.write_text(json.dumps(_shipped_v7()))
        assert main([str(new), str(prod)]) == 0
        out = capsys.readouterr().out
        assert out.rstrip().endswith("PROMOTION_DECISION=REJECT")
        assert "the bar records no validation geometry" in out


#: Each fingerprint field with a value that DIFFERS from the fixture default, used
#: where one differing value per field is enough.
_DIFFERENT: dict[str, object] = {
    "test_months": 6,
    "train_years": 3,
    "target_horizon_days": 126,
    "split_algorithm": "window_purge_v1",
    "sample_frequency_days": 1,
    "expanding_window": True,
    "purge_embargo_days_effective": 370,
}
#: Mismatches on BOTH sides of each integer default; for the label the OTHER
#: allowlisted algorithm (the only valid label that differs); for the window mode
#: the other boolean.
_OTHER_VALUES: list[tuple[str, object]] = [
    ("test_months", 6),
    ("test_months", 13),
    ("train_years", 1),
    ("train_years", 3),
    ("target_horizon_days", 126),
    ("target_horizon_days", 253),
    ("split_algorithm", "window_purge_v1"),
    ("sample_frequency_days", 4),
    ("sample_frequency_days", 6),
    ("sample_frequency_days", 1),
    ("sample_frequency_days", 21),
    ("expanding_window", True),
    ("purge_embargo_days_effective", 352),
    ("purge_embargo_days_effective", 354),
    ("purge_embargo_days_effective", 370),
]
#: The positive-whole-count fields: the four the trainer stamps today, plus the
#: effective embargo #2564 stamps.
_COUNT_FIELDS: tuple[str, ...] = (*_INT_GEOMETRY, "purge_embargo_days_effective")
#: Values refused BEFORE any equality. `True == 1` and `12.0 == 12` in Python, so an
#: equality alone would accept the default as a float; a numeric string is not a
#: count; zero and negative are not windows; a placeholder label matches itself; a
#: label outside the allowlist — a case variant, a padded one, a future version, a
#: plausible-looking invention — is not a split this gate knows; and the window mode
#: is a bool EXACTLY, because `0 == False` and `1 == True`.
_INVALID_VALUES: list[tuple[str, object]] = [
    *[
        (field, bad)
        for field in _COUNT_FIELDS
        for value in (_SPLIT_GEOMETRY[field],)
        for bad in (True, False, str(value), float(value), 0, -value, [value])
    ],
    *[
        ("split_algorithm", bad)
        for bad in (
            True,
            1,
            "",
            "   ",
            "unknown",
            "N/A",
            "none",
            [_SPLIT],
            "VAL_CAL_PURGE_V1",
            " val_cal_purge_v1",
            "val_cal_purge_v1 ",
            "val_cal_purge_v2",
            "window_purge",
            "TBD",
        )
    ],
    *[("expanding_window", bad) for bad in (0, 1, 0.0, 1.0, "false", "False", "true", "", [False])],
]


class TestTheSplitGeometryFingerprint:
    """`val_years` was the only geometry the gate could see (2026-10-14 review).

    A candidate trained with a different test window, training window, label
    horizon or split algorithm would have been divided by a bar measured under
    another geometry: `equities_gate.py` contained no `test_months`,
    `train_years`, purge or horizon at all. The bar now records a fingerprint
    (`metrics.gate_bar_<field>`; on the fallback, the artifact's own top-level
    fields) and the candidate's top-level fields must match it EXACTLY — absent
    on either side, invalid, or different is a REJECT naming the field, checked
    AFTER every refusal that existed before.
    """

    def test_the_public_field_list_is_the_one_these_fixtures_model(self) -> None:
        """`SPLIT_GEOMETRY_FIELDS` is what a bar re-measure must record. A field
        added to (or reordered in) the gate without the fixtures following goes
        red here rather than passing on fixtures that never carry it."""
        from sibyl.autopilot.equities_gate import SPLIT_GEOMETRY_FIELDS

        assert SPLIT_GEOMETRY_FIELDS == tuple(_SPLIT_GEOMETRY)

    def test_all_matching_reaches_the_IC_and_IR_decision(self) -> None:
        d = decide(_meta(0.060, ir=2.0), _recipe_bar())
        assert d.promote, d.reason
        assert d.ratio is not None and d.ir_ratio is not None
        assert d.split_geometry == tuple(_SPLIT_GEOMETRY.items())

    def test_all_matching_is_necessary_not_sufficient(self) -> None:
        """CONTROL: a matching fingerprint hands the decision to the IC/IR rule."""
        d = decide(_meta(0.060, ir=1.0), _recipe_bar())
        assert not d.promote
        assert d.reason == f"below {PROMOTE_RATIO:.0%} of the bar on: rank_ic_ir"
        assert d.split_geometry == tuple(_SPLIT_GEOMETRY.items())

    @pytest.mark.parametrize("how", ["missing", "null"])
    @pytest.mark.parametrize("field", list(_SPLIT_GEOMETRY))
    def test_a_RECIPE_bar_without_the_field_is_REJECTED_naming_it(
        self, field: str, how: str
    ) -> None:
        prod = _recipe_bar()
        if how == "missing":
            del prod["metrics"][f"gate_bar_{field}"]
        else:
            prod["metrics"][f"gate_bar_{field}"] = None
        d = decide(_meta(0.070, ir=3.0), prod)
        assert not d.promote
        assert f"the bar records no {field} (metrics.gate_bar_{field} is absent)" in d.reason
        assert f"record gate_bar_{field}" in d.reason, "the remedy names the field"
        assert d.ratio is None, "it must refuse BEFORE dividing"

    @pytest.mark.parametrize("how", ["missing", "null"])
    @pytest.mark.parametrize("field", list(_SPLIT_GEOMETRY))
    def test_a_candidate_without_the_field_is_REJECTED_naming_it(
        self, field: str, how: str
    ) -> None:
        cand = _meta(0.070, ir=3.0)
        if how == "missing":
            del cand[field]
        else:
            cand[field] = None
        d = decide(cand, _recipe_bar())
        assert not d.promote
        assert f"the candidate records no {field} (top-level {field} is absent)" in d.reason
        assert d.ratio is None

    @pytest.mark.parametrize("field", list(_SPLIT_GEOMETRY))
    def test_the_candidates_fingerprint_is_read_TOP_LEVEL_not_from_metrics(
        self, field: str
    ) -> None:
        """`trainer.py` stamps the geometry top-level, beside `val_years`; a value
        under `metrics` is not where the producer writes it."""
        cand = _meta(0.070, ir=3.0)
        cand["metrics"][field] = cand.pop(field)
        d = decide(cand, _recipe_bar())
        assert not d.promote
        assert f"the candidate records no {field}" in d.reason

    @pytest.mark.parametrize(("field", "other"), _OTHER_VALUES)
    def test_a_DIFFERENT_value_is_REJECTED_naming_both_sides(
        self, field: str, other: object
    ) -> None:
        default = _SPLIT_GEOMETRY[field]
        as_bar = decide(_meta(0.070, ir=3.0), _recipe_bar(**{f"gate_bar_{field}": other}))
        cand = _meta(0.070, ir=3.0)
        cand[field] = other
        as_candidate = decide(cand, _recipe_bar())
        for d, bar_value, new_value in ((as_bar, other, default), (as_candidate, default, other)):
            assert not d.promote
            assert "SPLIT GEOMETRY MISMATCH" in d.reason
            assert f"bar metrics.gate_bar_{field}={bar_value!r}" in d.reason
            assert f"candidate {field}={new_value!r}" in d.reason
            assert d.ratio is None

    @pytest.mark.parametrize(("field", "bad"), _INVALID_VALUES)
    def test_an_invalid_value_is_REJECTED_on_EITHER_side(self, field: str, bad: object) -> None:
        as_bar = decide(_meta(0.070, ir=3.0), _recipe_bar(**{f"gate_bar_{field}": bad}))
        cand = _meta(0.070, ir=3.0)
        cand[field] = bad
        as_candidate = decide(cand, _recipe_bar())
        for d, side in (
            (as_bar, f"bar metrics.gate_bar_{field}"),
            (as_candidate, f"candidate {field}"),
        ):
            assert not d.promote
            assert f"{side}={bad!r} is not a split geometry" in d.reason
            assert "MISMATCH" not in d.reason, "validity is checked BEFORE equality"
            assert d.ratio is None

    @pytest.mark.parametrize(("field", "bad"), _INVALID_VALUES)
    def test_the_same_invalid_value_on_BOTH_sides_is_not_agreement(
        self, field: str, bad: object
    ) -> None:
        """Equal is not valid: `"unknown" == "unknown"` and `12.0 == 12.0`."""
        cand = _meta(0.070, ir=3.0)
        cand[field] = bad
        d = decide(cand, _recipe_bar(**{f"gate_bar_{field}": bad}))
        assert not d.promote
        assert "is not a split geometry" in d.reason
        assert d.ratio is None

    @pytest.mark.parametrize("field", list(_SPLIT_GEOMETRY))
    def test_the_FALLBACK_bar_fingerprint_is_the_artifacts_own(self, field: str) -> None:
        """When the artifact stands in for the recipe it does so on geometry too: the
        trainer stamped these fields for the run that measured its rank_ic."""
        assert decide(_meta(0.060), _meta(0.0474)).promote
        prod = _meta(0.0474)
        prod[field] = _DIFFERENT[field]
        other = decide(_meta(0.060), prod)
        assert not other.promote
        assert "SPLIT GEOMETRY MISMATCH" in other.reason
        assert f"bar {field}={_DIFFERENT[field]!r}" in other.reason
        prod = _meta(0.0474)
        del prod[field]
        none = decide(_meta(0.060), prod)
        assert not none.promote
        assert f"the bar records no {field} ({field} is absent)" in none.reason

    @pytest.mark.parametrize("field", list(_SPLIT_GEOMETRY))
    def test_the_ARTIFACTS_fingerprint_is_not_read_as_the_recipe_bars(self, field: str) -> None:
        """The incumbent's top-level fields describe the DEPLOYED artifact, never
        the run that minted a recipe bar — the `val_years` rule, per field."""
        prod = _recipe_bar()
        del prod["metrics"][f"gate_bar_{field}"]
        prod[field] = _SPLIT_GEOMETRY[field]  # the artifact matches the candidate...
        d = decide(_meta(0.070, ir=3.0), prod)
        assert not d.promote, "...and must not stand in for the bar's missing label"
        assert f"the bar records no {field}" in d.reason
        prod = _recipe_bar()
        prod[field] = _DIFFERENT[field]  # the artifact differs, the bar matches
        assert decide(_meta(0.070, ir=3.0), prod).promote

    def test_the_EXISTING_refusals_keep_their_place_ahead_of_the_fingerprint(self) -> None:
        """Appended, not interleaved: every pre-existing refusal still wins when its
        own defect is present, even with every fingerprint field absent too."""
        bare = _meta(0.070, ir=3.0, split_geometry=False)
        assert (
            "VALIDATION GEOMETRY MISMATCH"
            in decide(_meta(0.070, ir=3.0, val_years=2, split_geometry=False), _recipe_bar()).reason
        )
        assert (
            "the bar records no validation geometry"
            in decide(bare, _recipe_bar(bar_val_years=None)).reason
        )
        assert (
            "metrics.gate_bar_rank_ic_ir is absent" in decide(bare, _recipe_bar(bar_ir=None)).reason
        )
        assert (
            "candidate metrics.rank_ic_ir is absent"
            in decide(_meta(0.070, ir=None, split_geometry=False), _recipe_bar()).reason
        )
        assert (
            "BASIS MISMATCH"
            in decide(_meta(0.070, "per_ticker_phase", split_geometry=False), _recipe_bar()).reason
        )
        assert (
            "the candidate records no validation geometry"
            in decide(
                _meta(0.070, ir=3.0, val_years=None, split_geometry=False), _recipe_bar()
            ).reason
        )

    @pytest.mark.parametrize("first", range(len(_SPLIT_GEOMETRY)))
    def test_the_fields_are_checked_in_a_FIXED_order(self, first: int) -> None:
        fields = list(_SPLIT_GEOMETRY)
        prod = _recipe_bar()
        cand = _meta(0.070, ir=3.0)
        for field in fields[first:]:
            del prod["metrics"][f"gate_bar_{field}"]
            del cand[field]
        assert f"the bar records no {fields[first]} " in decide(_meta(0.070, ir=3.0), prod).reason
        assert f"the candidate records no {fields[first]} " in decide(cand, _recipe_bar()).reason

    def test_within_a_field_the_BAR_is_checked_first(self) -> None:
        """Mirrors `val_years`: an unlabelled bar is the sharper diagnosis."""
        prod = _recipe_bar()
        del prod["metrics"]["gate_bar_test_months"]
        cand = _meta(0.070, ir=3.0)
        del cand["test_months"]
        assert "the bar records no test_months" in decide(cand, prod).reason

    @pytest.mark.parametrize("field", list(_SPLIT_GEOMETRY))
    def test_a_lone_fingerprint_label_is_a_HALF_RECORDED_bar(self, field: str) -> None:
        """A `gate_bar_<field>` with no `gate_bar_rank_ic` is a bar recorded by
        halves, refused rather than silently compared on the artifact."""
        prod = _meta(0.0474)
        prod["metrics"][f"gate_bar_{field}"] = _SPLIT_GEOMETRY[field]
        d = decide(_meta(0.060, ir=2.0), prod)
        assert not d.promote
        assert "half-recorded" in d.reason
        assert f"gate_bar_{field}" in d.reason

    def test_the_head_line_shows_the_matched_fingerprint(self) -> None:
        head, last = decide(_meta(0.060, ir=2.0), _recipe_bar()).render().split("\n")
        assert last == "PROMOTION_DECISION=PROMOTE"
        for token in (
            "test_months=12",
            "train_years=2",
            "target_horizon_days=252",
            f"split_algorithm={_SPLIT}",
            "sample_frequency_days=5",
            "expanding_window=False",
            "purge_embargo_days_effective=353",
            "new_val_years=3",
            "bar_val_years=3",
        ):
            assert token in head, f"{token!r} missing from {head!r}"


class TestTheFold1Fingerprint:
    """#2562 round 1: the fingerprint could not see the sampling stride, the window
    mode or the embargo, and it accepted any split label that matched itself.

    `sample_frequency_days` changes the IR's per-period basis (a weekly-sampled
    candidate's IR is not on a daily-sampled bar's footing), and the trainer stamps
    it today. `expanding_window` makes `train_years` inert, and the effective purge
    embargo moves every seam; #2564 stamps both. The split label is now an
    ALLOWLIST of the two names #2564 defines.
    """

    def test_the_panels_wrong_PROMOTE_a_stride_7_candidate_against_a_stride_1_bar(self) -> None:
        """The concrete input: candidate `sample_frequency_days=7`, bar 1, every
        other field matching, both ratios far above the bar. It PROMOTEd."""
        cand = _meta(0.070, ir=3.0)
        cand["sample_frequency_days"] = 7
        d = decide(cand, _recipe_bar(gate_bar_sample_frequency_days=1))
        assert not d.promote
        assert d.reason.startswith(
            "SPLIT GEOMETRY MISMATCH bar metrics.gate_bar_sample_frequency_days=1 "
            "candidate sample_frequency_days=7"
        ), d.reason
        assert d.ratio is None, "it must refuse BEFORE dividing"

    def test_the_same_stride_mismatch_on_the_FALLBACK_branch(self) -> None:
        cand = _meta(0.070, ir=3.0)
        cand["sample_frequency_days"] = 7
        prod = _meta(0.0474)
        prod["sample_frequency_days"] = 1
        d = decide(cand, prod)
        assert not d.promote
        assert "SPLIT GEOMETRY MISMATCH bar sample_frequency_days=1" in d.reason
        assert d.ratio is None

    def test_CONTROL_the_same_candidate_at_the_bars_stride_promotes(self) -> None:
        """Must-survive control: the stride check refuses on the MISMATCH, not on
        the field's presence or on the candidate's numbers."""
        cand = _meta(0.070, ir=3.0)
        cand["sample_frequency_days"] = 7
        d = decide(cand, _recipe_bar(gate_bar_sample_frequency_days=7))
        assert d.promote, d.reason
        assert ("sample_frequency_days", 7) in (d.split_geometry or ())

    @pytest.mark.parametrize("algorithm", sorted(_ALGORITHMS))
    def test_each_allowlisted_algorithm_is_compared(self, algorithm: str) -> None:
        cand = _meta(0.070, ir=3.0)
        cand["split_algorithm"] = algorithm
        d = decide(cand, _recipe_bar(gate_bar_split_algorithm=algorithm))
        assert d.promote, d.reason
        assert ("split_algorithm", algorithm) in (d.split_geometry or ())

    def test_the_public_allowlist_is_exactly_the_two_names(self) -> None:
        from sibyl.autopilot.equities_gate import SPLIT_ALGORITHMS

        assert SPLIT_ALGORITHMS == _ALGORITHMS

    @pytest.mark.parametrize(
        "label", ["window_purge_v2", "val_cal_purge", "Window_Purge_V1", "TBD"]
    )
    def test_an_unlisted_label_matching_on_BOTH_sides_is_REJECTED_naming_it(
        self, label: str
    ) -> None:
        """Agreement is not validity: a label nothing produces, recorded on both
        sides, used to satisfy the equality."""
        cand = _meta(0.070, ir=3.0)
        cand["split_algorithm"] = label
        d = decide(cand, _recipe_bar(gate_bar_split_algorithm=label))
        assert not d.promote
        assert f"bar metrics.gate_bar_split_algorithm={label!r} is not a split geometry" in d.reason
        assert "not a known split algorithm" in d.reason
        assert d.ratio is None

    @pytest.mark.parametrize("bad", [0, 1])
    def test_the_window_mode_is_a_bool_EXACTLY(self, bad: int) -> None:
        """`0 == False` and `1 == True`, so an integer would pass the equality."""
        cand = _meta(0.070, ir=3.0)
        cand["expanding_window"] = bad
        d = decide(cand, _recipe_bar(gate_bar_expanding_window=bool(bad)))
        assert not d.promote
        assert f"candidate expanding_window={bad!r} is not a split geometry" in d.reason
        assert "not a boolean" in d.reason

    def test_a_recorded_FALSE_window_mode_is_a_value_not_an_absence(self) -> None:
        """`False` is the common case (fixed window) and must not read as missing."""
        d = decide(_meta(0.070, ir=3.0), _recipe_bar(gate_bar_expanding_window=False))
        assert d.promote, d.reason
        assert ("expanding_window", False) in (d.split_geometry or ())

    def test_an_explicit_NO_EMBARGO_run_is_refused_not_compared(self) -> None:
        """The trainer accepts `purge_embargo_days=0` ("NO embargo at any seam"),
        so 0 is a legal stamp; the gate refuses it anyway, on both sides, as not
        a positive count. A split with no embargo leaks the label window into the
        next segment, and is never a like-for-like promotion candidate."""
        cand = _meta(0.070, ir=3.0)
        cand["purge_embargo_days_effective"] = 0
        d = decide(cand, _recipe_bar(gate_bar_purge_embargo_days_effective=0))
        assert not d.promote
        assert "is not a split geometry" in d.reason
        assert d.ratio is None

    def test_the_SHIPPED_v7_REJECTS_with_the_EXISTING_first_reason_after_fold_1(self) -> None:
        """Order kept: the fold-1 fields come AFTER every pre-existing check, so the
        weekly unit still prints the `val_years` reason first."""
        d = decide(_VY3_STAMPED, _shipped_v7())
        assert d.reason.startswith(
            "the bar records no validation geometry (metrics.gate_bar_val_years is absent)"
        )


class TestTheShippedBarAndTheFingerprint:
    """What the shipped incumbent and the real vy3 artifact do under the fingerprint."""

    @pytest.mark.parametrize("which", ["vy3", "vy3_stamped", "fixture"])
    def test_the_SHIPPED_v7_still_REJECTS_with_the_EXISTING_first_reason(self, which: str) -> None:
        """The fingerprint is appended after the `val_years` check, so Saturday's
        weekly unit prints the reason it printed before this change."""
        cand = {"vy3": _VY3, "vy3_stamped": _VY3_STAMPED, "fixture": _meta(0.070, ir=3.0)}[which]
        d = decide(cand, _shipped_v7())
        assert not d.promote
        assert d.reason.startswith(
            "the bar records no validation geometry (metrics.gate_bar_val_years is absent)"
        )
        assert d.ratio is None

    def test_the_shipped_bar_records_no_split_fingerprint(self) -> None:
        """A tripwire on the repo file, beside the `val_years` one: when the bar is
        re-measured and labelled this goes red, deliberately."""
        m = _shipped_v7()["metrics"]
        assert not set(_BAR_SPLIT_GEOMETRY) & set(m)

    def test_labelling_val_years_ALONE_is_no_longer_enough(self) -> None:
        """A re-measure that records only `gate_bar_val_years` is refused on the
        first fingerprint field: the bar must say what test window it scored on."""
        d = decide(_VY3_STAMPED, _shipped_v7(label_val_years=3))
        assert not d.promote
        assert d.reason.startswith(
            "the bar records no test_months (metrics.gate_bar_test_months is absent)"
        )

    def test_the_REAL_vy3_artifact_is_REJECTED_for_recording_no_split_algorithm(self) -> None:
        """Against a fully labelled bar, the artifact as the trainer writes it at
        this base (no `split_algorithm`) is refused naming the field — fail-closed
        until the window-purge PR stamps it."""
        d = decide(_VY3, _shipped_v7(label_val_years=3, label_split_geometry=True))
        assert not d.promote
        assert "the candidate records no split_algorithm" in d.reason
        assert d.ratio is None


class TestTheFingerprintHasAProducer:
    """The consumer is only alive if something WRITES the fields (the handicap
    check's lesson). Four of the seven are stamped by `trainer.py` today; the
    other three — `split_algorithm`, `expanding_window` and
    `purge_embargo_days_effective` — by the sibling window-purge PR (#2564)."""

    def test_the_trainer_stamps_the_integer_fingerprint_top_level(self, tmp_path) -> None:
        meta = _write_trainer_metadata(tmp_path)
        for field, expected in _INT_GEOMETRY.items():
            assert type(meta[field]) is int, f"{field}={meta.get(field)!r}"
            assert meta[field] == expected

    def test_the_horizon_stamp_follows_the_CONFIG(self, tmp_path) -> None:
        """Stamped from the config the run used, not from a constant."""
        assert (
            _write_trainer_metadata(tmp_path, target_horizon_days=126)["target_horizon_days"] == 126
        )

    def test_the_sampling_stamp_follows_the_CONFIG(self, tmp_path) -> None:
        assert (
            _write_trainer_metadata(tmp_path, sample_frequency_days=21)["sample_frequency_days"]
            == 21
        )

    def test_the_allowlist_is_pinned_to_the_trainers_SPLIT_ALGORITHM_constants(
        self, tmp_path
    ) -> None:
        """The gate's allowlist is a literal (the trainer binds lazily, and at this
        base defines no names to bind to); this pins it to the producer's
        `SPLIT_ALGORITHM_*` constants once #2564 is on main. A third algorithm
        added to the trainer goes red here until the gate lists it — a reviewed
        decision, not a silent widening.

        Skips while the trainer defines none — but the skip cannot outlive the
        producer: once the trainer STAMPS `split_algorithm`, an absent constant set
        is a failure, not a skip.
        """
        from sibyl.autopilot.equities_gate import SPLIT_ALGORITHMS

        trainer = pytest.importorskip("sibyl.domains.equities.trainer")
        produced = {
            value
            for name, value in vars(trainer).items()
            if name.startswith("SPLIT_ALGORITHM_") and isinstance(value, str)
        }
        if not produced:
            stamped = _write_trainer_metadata(tmp_path).get("split_algorithm")
            assert stamped is None, (
                f"the trainer stamps split_algorithm={stamped!r} but defines no "
                "SPLIT_ALGORITHM_* constants for this pin to read"
            )
            pytest.skip("the trainer defines no SPLIT_ALGORITHM_* constants yet (#2564)")
        assert produced == SPLIT_ALGORITHMS

    @pytest.mark.parametrize("field", _PENDING_GEOMETRY)
    def test_a_trainer_candidate_without_a_PENDING_field_is_refused_naming_it(
        self, tmp_path, field: str
    ) -> None:
        """Fail-closed until #2564 stamps the field: the earlier pending fields are
        set-defaulted (never overwritten), this one removed, so the test holds
        both before and after that PR lands."""
        cand = _write_trainer_metadata(tmp_path)
        for earlier in _PENDING_GEOMETRY[: _PENDING_GEOMETRY.index(field)]:
            cand.setdefault(earlier, _SPLIT_GEOMETRY[earlier])
        cand.pop(field, None)
        d = decide(cand, _recipe_bar())
        assert not d.promote
        assert f"the candidate records no {field} (top-level {field} is absent)" in d.reason
        assert d.ratio is None

    def test_a_trainer_artifact_without_split_algorithm_is_refused_as_a_bar(self, tmp_path) -> None:
        prod = _write_trainer_metadata(tmp_path)
        prod.pop("split_algorithm", None)
        d = decide(_meta(0.060), prod)
        assert not d.promote
        assert "the bar records no split_algorithm (split_algorithm is absent)" in d.reason

    def test_a_trainer_candidate_without_split_algorithm_is_refused(self, tmp_path) -> None:
        cand = _write_trainer_metadata(tmp_path)
        cand.pop("split_algorithm", None)
        d = decide(cand, _recipe_bar())
        assert not d.promote
        assert "the candidate records no split_algorithm" in d.reason
