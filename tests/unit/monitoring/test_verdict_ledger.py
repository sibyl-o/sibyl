"""B-7: the RSI verdict collector.

This is the durable, payload-bearing channel for a verdict. §2.1a originally
claimed blessing an exit code collapses it to 0, making `sealed` and `terminal
detection` byte-identical; that was RETRACTED — the status is preserved, and
`(Result, ExecMainStatus)` encodes all three states. What holds is narrower: a
blessed status is unconsumed (this deployment's exit-status consumers are all
failure-triggered; nothing is wired to `OnSuccess=`, which does exist),
unpersisted on the *transient* production launch path (the unit is unloaded once
it exits), and unelaborated (one code per detection is a bit, never the
evidence). The artifact carries what the integer cannot.

THE ACCEPTANCE TEST IS THE INCIDENT. Per the standing rule that a gate is
null-tested against the thing that motivated it, B-7 must demonstrate it would
have surfaced the two verdicts that actually sat unread — the canary HALT
(3 days) and the a6 TERMINAL (2 days). Fixtures below are the REAL artifacts,
copied verbatim from gmk.
"""

from __future__ import annotations

import json

# --- the real artifacts, verbatim from gmk -------------------------------

CANARY_HALT = json.dumps(
    {
        "refused": False,
        "composition": {
            "total": 640,
            "committed": 640,
            "fail": 104,
            "duplicate": 323,
            "abstained": 207,
            "invalid_artifact": 6,
        },
        "provenance": {
            "geometry_sha256": "73e15603f4c38ed219fe14c80e65f7303763a49e0bb49d219cdd5f790bced83f",
            "instrument_git_sha": "af20439aeef8c5f057b793f8c0e6b18bc0e45c5c",
            "model": "claude-sonnet-5",
            "attempt": 3,
            "started_at": "2026-08-20T15:14:48.983491+00:00",
        },
        "written_at": "2026-08-20T16:26:22.622624+00:00",
        "passed": False,
        "reason": (
            "crit1 max-passes 0 <= 3: True; crit2 not-extreme (attained-max=True, "
            "ties included): False; crit3 per-event KS p=0.0000 > 0.01 "
            "(n_canary=10504, n_null=11513899): False"
        ),
        "max_armblock_passes": 0,
        "threshold": 3,
        "ks_pvalue": 0.0,
    }
)

A6_TERMINAL_OUTCOME = json.dumps(
    {
        "outcome": "terminal",
        "detail": "seal=1786bbce6ba4030d553164bda5921f16ed62555bbb5b00e7ce6d440bc4ddbf8e",
        "at": "2026-08-21T13:08:55.361673+00:00",
    }
)

A6_DERIVATION = json.dumps(
    {
        "viable": False,
        "run4_launch": False,
        "terminal_finding": "pass_fraction_endpoint_inviable_at_feasible_scale",
        "corpus_sha256": "1786bbce6ba4030d553164bda5921f16ed62555bbb5b00e7ce6d440bc4ddbf8e",
        "provenance": {
            "script_sha256": "204a26bdecaa0e1c70e28de56297b8a606ce4149f39a195083bb4af86cec289b",
            "geometry_sha256": "73e15603f4c38ed219fe14c80e65f7303763a49e0bb49d219cdd5f790bced83f",
            "base_seed": 20260820,
        },
    }
)

A7_SWEEP_CLEAN = json.dumps({"verdict": "satisfiable", "launch_blocked_by": []})


class TestAcceptanceReplayTheLostVerdicts:
    """The null test: would B-7 have surfaced what was actually missed?"""

    def test_canary_halt_is_extracted_and_actionable(self) -> None:
        from sibyl.monitoring.verdict_ledger import extract_verdict

        v = extract_verdict("data/research/rsi_run3/canary_run3_verdict.json", CANARY_HALT)

        assert v is not None
        assert v.outcome == "HALT"
        assert v.actionable is True, "a HALT demands the operator; it sat 3 days"
        assert "crit2" in v.headline or "crit3" in v.headline, (
            "the headline must carry WHY, not just that something happened — a bare "
            "'new verdict' ping recreates the read-latency problem inside the new channel"
        )
        assert v.run == "rsi_run3"

    def test_a6_terminal_outcome_is_extracted_and_actionable(self) -> None:
        from sibyl.monitoring.verdict_ledger import extract_verdict

        v = extract_verdict("data/research/rsi_run4/attempt2/outcome.json", A6_TERMINAL_OUTCOME)

        assert v is not None
        assert v.outcome == "TERMINAL"
        assert v.actionable is True
        assert v.run == "rsi_run4"
        assert v.attempt == "attempt2"

    def test_a6_derivation_carries_the_terminal_finding_in_the_headline(self) -> None:
        from sibyl.monitoring.verdict_ledger import extract_verdict

        v = extract_verdict("data/research/rsi_run4/attempt2/derivation_report.json", A6_DERIVATION)

        assert v is not None
        assert v.outcome == "TERMINAL"
        assert "pass_fraction_endpoint_inviable_at_feasible_scale" in v.headline

    def test_a_clean_sweep_is_recorded_but_not_actionable(self) -> None:
        from sibyl.monitoring.verdict_ledger import extract_verdict

        v = extract_verdict(
            "data/research/rsi_run4_a7/prelaunch/sweep_artifact.json", A7_SWEEP_CLEAN
        )

        assert v is not None
        assert v.outcome == "SATISFIABLE"
        assert v.actionable is False, "a clean gate is recorded, not paged"


class TestAbsenceAndMalformedAreRows:
    """Panel F4 (Kimi): 'Absence must be a row, not silence.' The worst silent
    path is a unit that completes and writes nothing — 'emits nothing when
    nothing changed' must never cover that."""

    def test_partial_json_yields_an_actionable_unparseable_row(self) -> None:
        from sibyl.monitoring.verdict_ledger import UNPARSEABLE, extract_verdict

        truncated = '{"outcome": "terminal", "detail": "seal=17'  # writer raced

        v = extract_verdict("data/research/rsi_run4/attempt2/outcome.json", truncated)

        assert v is not None, "a malformed verdict is still a verdict we did not receive"
        assert v.outcome == UNPARSEABLE
        assert v.actionable is True

    def test_a_completed_run_with_no_artifact_yields_a_no_artifact_row(self) -> None:
        from sibyl.monitoring.verdict_ledger import NO_ARTIFACT, reconcile_run

        rows = reconcile_run(run="rsi_run4_a7", attempt="attempt1", verdicts=[])

        assert len(rows) == 1
        assert rows[0].outcome == NO_ARTIFACT
        assert rows[0].actionable is True
        assert "rsi_run4_a7" in rows[0].headline

    def test_a_run_that_produced_verdicts_gets_no_absence_row(self) -> None:
        from sibyl.monitoring.verdict_ledger import extract_verdict, reconcile_run

        v = extract_verdict("data/research/rsi_run4/attempt2/outcome.json", A6_TERMINAL_OUTCOME)
        assert v is not None

        rows = reconcile_run(run="rsi_run4", attempt="attempt2", verdicts=[v])

        assert rows == [v], "no absence row when a verdict exists"

    def test_unrecognised_artifact_name_is_not_silently_ignored(self) -> None:
        """Appendix A's meta-deny lesson: a new file matches nothing at creation.
        A verdict-shaped file we do not recognise must surface, not vanish."""
        from sibyl.monitoring.verdict_ledger import UNPARSEABLE, classify_unknown

        v = classify_unknown("data/research/rsi_run5/final_ruling.json")

        assert v.outcome == UNPARSEABLE
        assert v.actionable is True
        assert "final_ruling.json" in v.headline


class TestIngestIdentity:
    """Panel F4 (OpenAI/Grok/Kimi/GLM, converging): the key must distinguish
    'same bytes, re-scanned' from 'same key, different bytes'. The first is a
    safe no-op that makes restart-rescan idempotent; the second is an integrity
    violation and must never be silently dropped."""

    def _v(self, outcome: str, text: str):
        from sibyl.monitoring.verdict_ledger import extract_verdict

        v = extract_verdict("data/research/rsi_run4/attempt2/outcome.json", text)
        assert v is not None
        return v

    def test_identical_rescan_is_a_duplicate_no_op(self) -> None:
        from sibyl.monitoring.verdict_ledger import ingest

        v = self._v("TERMINAL", A6_TERMINAL_OUTCOME)

        result = ingest([v], v)

        assert result.action == "duplicate"
        assert result.rows == [v], "re-scanning the same bytes must not append"

    def test_same_key_different_content_is_a_conflict_not_a_drop(self) -> None:
        import json as _json

        from sibyl.monitoring.verdict_ledger import ingest

        first = self._v("TERMINAL", A6_TERMINAL_OUTCOME)
        mutated = _json.loads(A6_TERMINAL_OUTCOME)
        mutated["outcome"] = "sealed"  # same path+run+attempt, different verdict
        second = self._v("SEALED", _json.dumps(mutated))

        result = ingest([first], second)

        assert result.action == "conflict", (
            "an in-place mutation of a recorded verdict is research-critical — "
            "never a silent overwrite and never a silent drop"
        )
        assert result.actionable is True
        assert len(result.rows) == 2, "both versions must remain on the record"

    def test_a_genuinely_new_verdict_appends(self) -> None:
        from sibyl.monitoring.verdict_ledger import extract_verdict, ingest

        first = self._v("TERMINAL", A6_TERMINAL_OUTCOME)
        other = extract_verdict("data/research/rsi_run3/canary_run3_verdict.json", CANARY_HALT)
        assert other is not None

        result = ingest([first], other)

        assert result.action == "appended"
        assert len(result.rows) == 2


class TestPrelaunchBundleHasItsOwnAdapter:
    """Found by running extraction against the REAL gmk artifacts, not fixtures.

    prelaunch_bundle.json was pointed at the sweep adapter out of laziness. The
    bundle has no `verdict` field — it reports `ok` plus per-gate sub-results —
    so it extracted as UNPARSEABLE. Fail-closed behaved correctly (it flagged
    rather than inventing a fieldless record), but this is precisely the
    'per-artifact adapters, not one permissive parser' rule the module docstring
    states and this code broke.
    """

    BUNDLE_OK = json.dumps(
        {
            "ok": True,
            "envelope": {"ok": True},
            "decision_null_mc": {
                "ok": True,
                "rate": 0.0035,
                "within_ceiling": True,
                "non_inert": True,
            },
            "extension_independence": {"ok": True, "correlation": -0.0035},
            "eta_freeze": {"eta": 0.1},
            "provenance": {"base_seed": 20260828},
        }
    )

    BUNDLE_BAD = json.dumps(
        {
            "ok": False,
            "envelope": {"ok": True},
            "decision_null_mc": {"ok": False, "non_inert": False},
            "extension_independence": {"ok": True},
        }
    )

    def test_a_green_bundle_is_routine(self) -> None:
        from sibyl.monitoring.verdict_ledger import extract_verdict

        v = extract_verdict(
            "data/research/rsi_run4_a7/prelaunch/prelaunch_bundle.json", self.BUNDLE_OK
        )

        assert v is not None
        assert v.outcome == "GATES_GREEN"
        assert v.actionable is False

    def test_a_red_bundle_is_actionable_and_names_the_failing_gate(self) -> None:
        from sibyl.monitoring.verdict_ledger import extract_verdict

        v = extract_verdict(
            "data/research/rsi_run4_a7/prelaunch/prelaunch_bundle.json", self.BUNDLE_BAD
        )

        assert v is not None
        assert v.outcome == "GATES_RED"
        assert v.actionable is True
        assert "decision_null_mc" in v.headline, "say WHICH gate failed"

    def test_non_inert_is_surfaced_because_it_is_the_a6_repair(self) -> None:
        """`non_inert` is the field that distinguishes A7 from the A6 terminal
        finding — a zero-pass null makes the endpoint structurally blind. It
        belongs in the headline, not buried."""
        from sibyl.monitoring.verdict_ledger import extract_verdict

        v = extract_verdict(
            "data/research/rsi_run4_a7/prelaunch/prelaunch_bundle.json", self.BUNDLE_OK
        )

        assert v is not None
        assert "non_inert" in v.headline


class TestRevisedLineageStillDedups:
    """A lineage that has legitimately been revised must still dedup on re-scan.

    MEASURED DEFECT (gmk, 2026-08-26): the live ledger held 40 rows carrying only
    2 distinct ``content_sha256`` values, growing by one every 5-minute tick.
    ``ingest`` returned on the FIRST identity match, so once the ledger held both
    payload A and its revision B, every later scan of B was compared against A,
    reported ``conflict``, and appended B again — unbounded, ~288 rows/day.

    The delivery ack-fold masked it (``delivered=0``), which is why it showed up
    as ledger growth rather than as operator pages.
    """

    def _v(self, text: str):
        from sibyl.monitoring.verdict_ledger import extract_verdict

        v = extract_verdict("data/research/rsi_run4/attempt2/outcome.json", text)
        assert v is not None
        return v

    def test_rescanning_a_recorded_revision_is_a_duplicate(self) -> None:
        import json as _json

        from sibyl.monitoring.verdict_ledger import ingest

        first = self._v(A6_TERMINAL_OUTCOME)
        mutated = _json.loads(A6_TERMINAL_OUTCOME)
        mutated["outcome"] = "sealed"
        second = self._v(_json.dumps(mutated))

        # The revision itself is a real conflict — that must not change.
        r1 = ingest([first], second)
        assert r1.action == "conflict", "a genuine revision is still research-critical"

        # But re-scanning that SAME revision is a no-op, not a fresh conflict.
        r2 = ingest(r1.rows, second)
        assert r2.action == "duplicate", "re-scan of recorded bytes must not append"
        assert r2.rows == r1.rows, "ledger must not grow on an unchanged re-scan"

    def test_a_third_distinct_payload_is_still_a_conflict(self) -> None:
        # The null: dedup must not blind the ledger to a NEW revision.
        import json as _json

        from sibyl.monitoring.verdict_ledger import ingest

        first = self._v(A6_TERMINAL_OUTCOME)
        m2 = _json.loads(A6_TERMINAL_OUTCOME)
        m2["outcome"] = "sealed"
        second = self._v(_json.dumps(m2))
        m3 = _json.loads(A6_TERMINAL_OUTCOME)
        m3["outcome"] = "instrument_refusal"
        third = self._v(_json.dumps(m3))

        rows = ingest(ingest([first], second).rows, third)
        assert rows.action == "conflict"
        assert len(rows.rows) == 3
