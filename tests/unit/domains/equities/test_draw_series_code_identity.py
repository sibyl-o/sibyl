"""Two rows computed under different feature-code regimes must be tellable apart.

`metrics.basis` fail-closes on how a metric was SAMPLED. Nothing fail-closed on
what the FEATURES were — and PR #2115 moves them: a naive `as_of` carrying a time
resolves to an exact-instant cut instead of being refused, so the gkx
market-relative features (`beta`, `beta_squared`, `coskewness`, `downside_beta`)
gain a populated SPY block where they previously got an empty one. Draws either
side of that merge are two measurement processes in one append-only file, and
pooling them into one `sd` is the NARROWING direction: TODOS VS-20 derives a halt
floor as `reference - k*sd`, so a smaller sd RAISES the floor and halts a healthy
book. The revalidation gate's next fire is 2026-10-01.

So a row records which build computed it. The load-bearing constraint is that the
stamp is recorded and NEVER hashed: a provenance stamp folded into an identity
digest forks the identity on every deploy, and an append-only series then never
accumulates. `TestIdentityIsUntouched` is the test that pins that.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from sibyl.domains.equities.draw_series import (
    CODE_BUILD_FIELD,
    CODE_BUILD_SOURCE_ARTIFACT,
    CODE_BUILD_SOURCE_FIELD,
    CODE_BUILD_SOURCE_WRITER_ENV,
    CODE_REGIME_UNKNOWN,
    CODE_REGIME_UNSTAMPED,
    IDENTITY_FIELDS,
    append_live_row,
    code_regime_of,
    draw_id_for,
    harvest,
    read_artifact,
    replicate_group_for,
    resolve_code_build,
)

BASIS = "shared_calendar_cross_section"
SHA_A = "a" * 40
SHA_B = "b" * 40


def _meta(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "n_features": 108,
        "model_type": "lambdarank",
        "target_horizon_days": 252,
        "trained_at": "2026-09-08T00:00:00+00:00",
        "random_state": 42,
        "best_iteration": 6,
        "metrics": {
            "rank_ic": 0.031,
            "rank_ic_ir": 0.8,
            "n_periods": 50,
            "basis": BASIS,
            "artifact_trained_on_basis": BASIS,
            "artifact_scored_on_basis": BASIS,
        },
    }
    doc["metrics"].update(over.pop("metrics", {}))
    doc.update(over)
    return doc


def _artifact(root: Path, name: str, doc: dict[str, Any]) -> Path:
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    p = d / "metadata.json"
    p.write_text(json.dumps(doc), encoding="utf-8")
    return p


def _live(meta: Path, series: Path) -> str | None:
    series.parent.mkdir(parents=True, exist_ok=True)
    return append_live_row(meta, series, models_root=meta.parent.parent)


def _rows(series: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in series.read_text().splitlines() if line.strip()]


class TestARowCarriesTheBuild:
    def test_a_harvested_row_carries_the_artifacts_stated_build(self, tmp_path: Path) -> None:
        models = tmp_path / "models"
        _artifact(models, "equities_v9_20260908", _meta(build_sha=SHA_A))
        series = tmp_path / "data" / "equities" / "draw_series.jsonl"

        harvest(models, series)

        (row,) = _rows(series)
        assert row[CODE_BUILD_FIELD] == SHA_A
        assert row[CODE_BUILD_SOURCE_FIELD] == CODE_BUILD_SOURCE_ARTIFACT
        assert CODE_BUILD_FIELD not in row["absent_fields"]

    def test_a_live_row_carries_the_writers_exec_pinned_build(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The trainer IS the producer, so its env sha is the artifact's regime."""
        monkeypatch.setenv("SIBYL_BUILD_SHA", SHA_B)
        models = tmp_path / "models"
        meta = _artifact(models, "equities_v9_20260908", _meta())
        series = tmp_path / "data" / "equities" / "draw_series.jsonl"

        assert _live(meta, series)

        (row,) = _rows(series)
        assert row[CODE_BUILD_FIELD] == SHA_B
        assert row[CODE_BUILD_SOURCE_FIELD] == CODE_BUILD_SOURCE_WRITER_ENV

    def test_the_artifacts_own_statement_beats_the_writers_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A producer's claim about itself outlives the run; an env does not.

        It also keeps a live row and a later harvest of the same artifact from
        disagreeing about the regime.
        """
        monkeypatch.setenv("SIBYL_BUILD_SHA", SHA_B)
        models = tmp_path / "models"
        meta = _artifact(models, "equities_v9_20260908", _meta(build_sha=SHA_A))
        series = tmp_path / "data" / "equities" / "draw_series.jsonl"

        assert _live(meta, series)

        (row,) = _rows(series)
        assert row[CODE_BUILD_FIELD] == SHA_A
        assert row[CODE_BUILD_SOURCE_FIELD] == CODE_BUILD_SOURCE_ARTIFACT


class TestIdentityIsUntouched:
    """THE CONSTRAINT. A build stamp must never enter the identity digest.

    This repo has paid for the opposite once: `instrument_sha` was folded into an
    A9 corpus-row digest, so a merge landing 1h56m into a 7.4-hour baseline
    expired the reference with zero draws moved. Here the same mistake would fork
    `replicate_group` on every deploy — the collapse would stop collapsing, the
    dispersion would be taken over replicates counted twice, and the resulting sd
    would be biased NARROW, which raises a `reference - k*sd` halt floor.
    """

    def test_identity_is_unchanged_by_a_differing_build_sha(self) -> None:
        base = {k: "x" for k in IDENTITY_FIELDS}
        a = {**base, CODE_BUILD_FIELD: SHA_A, CODE_BUILD_SOURCE_FIELD: "artifact_metadata"}
        b = {**base, CODE_BUILD_FIELD: SHA_B, CODE_BUILD_SOURCE_FIELD: "live_writer_env"}

        assert draw_id_for(a) == draw_id_for(b)
        assert replicate_group_for(a) == replicate_group_for(b)

    def test_two_builds_of_one_artifact_collapse_to_one_observation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """End-to-end: the same measurement read under two builds is ONE draw.

        The unit test above pins the hash; this pins the consequence a consumer
        actually feels — that a deploy between two reads does not split the
        observation.
        """
        models = tmp_path / "models"
        meta = _artifact(models, "equities_v9_20260908", _meta())
        series_a = tmp_path / "a.jsonl"
        series_b = tmp_path / "b.jsonl"

        monkeypatch.setenv("SIBYL_BUILD_SHA", SHA_A)
        assert _live(meta, series_a)
        monkeypatch.setenv("SIBYL_BUILD_SHA", SHA_B)
        assert _live(meta, series_b)

        (row_a,) = _rows(series_a)
        (row_b,) = _rows(series_b)
        assert row_a[CODE_BUILD_FIELD] != row_b[CODE_BUILD_FIELD], "the regimes must differ"
        assert row_a["draw_id"] == row_b["draw_id"]
        assert row_a["replicate_group"] == row_b["replicate_group"]

    def test_the_stamp_is_not_an_identity_field(self) -> None:
        """Stated directly too, so the reason survives a refactor of the above."""
        assert CODE_BUILD_FIELD not in IDENTITY_FIELDS
        assert CODE_BUILD_SOURCE_FIELD not in IDENTITY_FIELDS


class TestUnavailableIsRecordedAsUnknown:
    """Never the CURRENT build. `alpha_event_ledger.regime_id` carries 1.1M rows
    of a literal `1` because a missing signal became a default bucket."""

    def test_no_stated_build_and_no_env_records_null(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        models = tmp_path / "models"
        meta = _artifact(models, "equities_v9_20260908", _meta())
        series = tmp_path / "data" / "equities" / "draw_series.jsonl"

        assert _live(meta, series)

        (row,) = _rows(series)
        assert row[CODE_BUILD_FIELD] is None
        assert row[CODE_BUILD_SOURCE_FIELD] is None
        # Named, like every other honest gap in this series.
        assert CODE_BUILD_FIELD in row["absent_fields"]
        assert code_regime_of(row) == CODE_REGIME_UNKNOWN

    def test_the_harvester_never_stamps_its_OWN_build(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The reader's build says nothing about an artifact written months ago.

        This is the exact shape of the failure the field exists to prevent: a
        harvest run under today's build would relabel every unstamped historical
        draw as today's regime, and the pooling would become invisible instead of
        merely undetected.
        """
        monkeypatch.setenv("SIBYL_BUILD_SHA", SHA_A)
        models = tmp_path / "models"
        _artifact(models, "equities_v9_20260908", _meta())
        series = tmp_path / "data" / "equities" / "draw_series.jsonl"

        harvest(models, series)

        (row,) = _rows(series)
        assert row[CODE_BUILD_FIELD] is None, "the harvester claimed its own build"
        assert code_regime_of(row) == CODE_REGIME_UNKNOWN

    def test_a_blank_or_non_string_stated_build_is_unknown_not_a_value(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        for bad in ("", "   ", 7, True, ["sha"], {"sha": SHA_A}, None):
            sha, source = resolve_code_build({"build_sha": bad}, writer_env_sha=None)
            assert sha is None, f"{bad!r} was accepted as a build sha"
            assert source is None

    def test_the_resolver_does_not_fall_back_to_the_checkout(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """`build_sha_pinned`, never `build_sha`.

        The display resolver falls back to the deploy stamp file and to
        `git rev-parse HEAD`, both of which describe THE CHECKOUT. A run still on
        build A would start reporting B the instant a deploy rewrote the stamp —
        an over-claim, in the flattering direction, in a series that feeds a
        pre-registered decision.
        """
        monkeypatch.delenv("SIBYL_BUILD_SHA", raising=False)
        assert resolve_code_build({}, writer_env_sha=None) == (None, None)


class TestALegacyRowReadsWithoutInventingAValue:
    """The ~8 rows already banked on gmk predate the field and are never rewritten."""

    def test_a_row_with_no_key_is_unstamped_not_unknown_and_not_a_sha(self) -> None:
        legacy = {"draw_id": "abc", "replicate_group": "def", "rank_ic": 0.0144}
        assert code_regime_of(legacy) == CODE_REGIME_UNSTAMPED
        assert code_regime_of(legacy) != CODE_REGIME_UNKNOWN

    def test_the_three_states_are_mutually_distinguishable(self) -> None:
        assert code_regime_of({}) == CODE_REGIME_UNSTAMPED
        assert code_regime_of({CODE_BUILD_FIELD: None}) == CODE_REGIME_UNKNOWN
        assert code_regime_of({CODE_BUILD_FIELD: SHA_A}) == SHA_A
        assert len({CODE_REGIME_UNSTAMPED, CODE_REGIME_UNKNOWN, SHA_A}) == 3

    def test_harvesting_into_a_series_of_legacy_rows_does_not_crash(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Dedup and the readback both walk rows that lack the key."""
        monkeypatch.setenv("SIBYL_BUILD_SHA", SHA_A)
        series = tmp_path / "data" / "equities" / "draw_series.jsonl"
        series.parent.mkdir(parents=True, exist_ok=True)
        # Shaped like a real pre-stamp row: no `code_build_sha` anywhere.
        series.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "draw_id": "deadbeefdeadbeef",
                    "replicate_group": "0123456789abcdef",
                    "basis": BASIS,
                    "rank_ic": 0.0144,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        models = tmp_path / "models"
        _artifact(models, "equities_v9_20260908", _meta(build_sha=SHA_B))

        result = harvest(models, series)

        assert result.appended_draws == 1
        legacy, fresh = _rows(series)
        assert CODE_BUILD_FIELD not in legacy, "an existing row was rewritten"
        assert code_regime_of(legacy) == CODE_REGIME_UNSTAMPED
        assert code_regime_of(fresh) == SHA_B


class TestReadArtifactDefaultsToNotStamping:
    def test_read_artifact_needs_the_env_sha_passed_explicitly(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The default is the safe one: a reader stamps nothing unless it says so."""
        monkeypatch.setenv("SIBYL_BUILD_SHA", SHA_A)
        models = tmp_path / "models"
        meta = _artifact(models, "equities_v9_20260908", _meta())

        silent = read_artifact(meta, source_root=models)
        stamped = read_artifact(meta, source_root=models, writer_env_sha=SHA_B)

        assert silent.values[CODE_BUILD_FIELD] is None  # type: ignore[union-attr]
        assert stamped.values[CODE_BUILD_FIELD] == SHA_B  # type: ignore[union-attr]
        # And the two are still the SAME draw.
        assert silent.draw_id() == stamped.draw_id()  # type: ignore[union-attr]
