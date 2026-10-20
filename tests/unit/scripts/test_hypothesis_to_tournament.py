"""Unit tests for scripts/hypothesis_to_tournament.py."""

from __future__ import annotations

import importlib.util
import re
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "hypothesis_to_tournament.py"

spec = importlib.util.spec_from_file_location("hypothesis_to_tournament", SCRIPT_PATH)
assert spec is not None and spec.loader is not None
mod = importlib.util.module_from_spec(spec)
# dataclasses(frozen=True) needs the module in sys.modules at decoration time
sys.modules["hypothesis_to_tournament"] = mod
spec.loader.exec_module(mod)


# This module exercises materialization MECHANICS (dedup, capacity, dry-run,
# registration) — NOT equities catalog membership, which is covered by
# test_hyp_to_tour_validator.py. The emission-time catalog validation would
# otherwise filter these tests' synthetic feature names (and no-op-skip them), so
# make the catalog accept them here. The validation logic itself is tested with a
# real filter in the dedicated module.
_ACCEPTED_TEST_FEATURES = ["valid_under_used_feature", "momentum_volume_lifecycle"]


@pytest.fixture(autouse=True)
def _accept_test_features(monkeypatch):
    monkeypatch.setattr(
        mod, "under_used_features", lambda *a, **k: list(_ACCEPTED_TEST_FEATURES), raising=True
    )
    monkeypatch.setattr(
        mod, "parent_features", lambda *a, **k: list(_ACCEPTED_TEST_FEATURES), raising=True
    )


# ---------------------------------------------------------------------------
# Fixture helpers
# ---------------------------------------------------------------------------


def _ticket(
    *,
    ticket_id: int = 1,
    title: str = "test challenger",
    domain: str = "equities",
    origin: str = "weekly_synthesis",
    feature_additions: list[str] | None = None,
    rationale: str = "because reasons",
):
    """Build a fake Ticket-shaped object."""
    payload = {
        "origin": origin,
        "title": title,
        "rationale": rationale,
        "domain": domain,
        # Default to a catalog-accepted feature (see _accept_test_features) so a
        # default ticket is a real proposal, not a no-op the new emission-time
        # guard would skip. Pass feature_additions=[] explicitly to test no-ops.
        "feature_additions": (
            feature_additions if feature_additions is not None else ["valid_under_used_feature"]
        ),
        "feature_subset": None,
    }
    t = MagicMock()
    t.ticket_id = ticket_id
    t.payload = payload
    return t


def _fake_tournament():
    """In-memory tournament that records register_challenger calls.

    ``state.challengers`` is a real dict so the converter's title-dedup pass
    (which iterates existing challenger names) sees registrations.
    """
    t = MagicMock()
    t.registered = []
    t.state.challengers = {}

    def _register(spec):
        t.registered.append(spec)
        t.state.challengers[spec.name] = {"active": True}

    t.register_challenger.side_effect = _register
    return t


def _fake_queue():
    q = MagicMock()
    q.enqueued = []  # (kind, payload) tuples
    q.completed = []  # (ticket_id, outcome) tuples
    q.failed = []  # (ticket_id, msg, retry) tuples
    q.released = []  # (ticket_id, note) tuples — budget-free requeues

    def _enqueue(kind, payload, **kwargs):
        ticket_id = 1000 + len(q.enqueued)
        q.enqueued.append((kind, payload))
        return ticket_id

    def _complete(ticket_id, outcome=None, **kwargs):
        q.completed.append((ticket_id, outcome))

    def _fail(ticket_id, error_message, retry=False):
        q.failed.append((ticket_id, error_message, retry))

    def _release(ticket_id, note=""):
        q.released.append((ticket_id, note))

    q.enqueue.side_effect = _enqueue
    q.complete.side_effect = _complete
    q.fail.side_effect = _fail
    q.release.side_effect = _release
    return q


# ===========================================================================
# Slug
# ===========================================================================


_HASH_TAIL = re.compile(r"-[0-9a-f]{8}$")


def _strip_hash(slug: str) -> str:
    """Drop the 8-hex content-hash suffix so the prefix can be asserted."""
    return _HASH_TAIL.sub("", slug)


class TestSlugify:
    def test_basic_slug(self):
        # The body now carries a full-title hash suffix; the prefix is stable.
        slug = mod.slugify_challenger_name("Momentum overlay", ticket_id=42)
        assert _strip_hash(slug) == "hyp-42-momentum-overlay"
        assert _HASH_TAIL.search(slug), "expected a content-hash suffix"

    def test_strips_special_chars(self):
        slug = mod.slugify_challenger_name("ROIC w/ FF5 + momentum!", ticket_id=7)
        assert _strip_hash(slug) == "hyp-7-roic-w-ff5-momentum"

    def test_collapses_multiple_dashes(self):
        assert _strip_hash(mod.slugify_challenger_name("a -- b -- c", ticket_id=3)) == "hyp-3-a-b-c"

    def test_empty_title_falls_back_to_ticket_id(self):
        assert mod.slugify_challenger_name("", ticket_id=99) == "hyp-99"

    def test_only_special_chars_falls_back_to_ticket_id(self):
        assert mod.slugify_challenger_name("!!! ???", ticket_id=12) == "hyp-12"

    def test_truncates_long_titles(self):
        long_title = "x" * 200
        slug = mod.slugify_challenger_name(long_title, ticket_id=1)
        # Format: hyp-{ticket_id}-{<=50 chars}-{8-hex hash}
        assert slug.startswith("hyp-1-")
        assert len(slug) <= len("hyp-1-") + 50 + len("-deadbeef")

    def test_long_titles_sharing_a_50char_prefix_get_distinct_slugs(self):
        # re-audit 2026-06-10: a bare 50-char truncation collapsed two distinct
        # titles that share the first 50 chars (a trailing quarter/date). The
        # full-title hash keeps them distinct so neither is silently dropped.
        base = "short interest squeeze on small cap technology stocks"
        a = mod.slugify_challenger_name(f"{base} Q1 2026", ticket_id=1)
        b = mod.slugify_challenger_name(f"{base} Q2 2026", ticket_id=1)
        assert _strip_hash(a) == _strip_hash(b)  # same 50-char prefix
        assert a != b  # but distinct full slugs (hash differs)

    def test_identical_titles_get_identical_body(self):
        a = mod.title_slug("Short Interest Squeeze!")
        b = mod.title_slug("short interest squeeze")
        assert a == b  # normalization + hash are deterministic

    def test_preserves_underscores_in_input(self):
        # Input underscores are converted to dashes since slug regex
        # only allows alphanumerics and `-`.
        slug = mod.slugify_challenger_name("snake_case_title", ticket_id=5)
        assert _strip_hash(slug) == "hyp-5-snake-case-title"

    def test_ticket_id_unique_even_with_same_title(self):
        a = mod.slugify_challenger_name("same title", ticket_id=1)
        b = mod.slugify_challenger_name("same title", ticket_id=2)
        assert a != b


# ===========================================================================
# Spec construction
# ===========================================================================


class TestSpecKwargs:
    def test_basic_payload(self):
        kw = mod._spec_kwargs_from_payload(
            {
                "rationale": "buy low",
                "feature_additions": ["a", "b"],
                "feature_subset": None,
            },
            challenger_name="hyp-1-test",
            source_ticket_id=1,
        )
        assert kw["name"] == "hyp-1-test"
        assert kw["feature_additions"] == ["a", "b"]
        assert kw["feature_subset"] is None
        assert kw["source_ticket_id"] == 1
        assert kw["notes"] == "buy low"

    def test_malformed_feature_additions_falls_back_to_empty(self):
        kw = mod._spec_kwargs_from_payload(
            {"feature_additions": "not-a-list"},
            challenger_name="x",
            source_ticket_id=1,
        )
        assert kw["feature_additions"] == []

    def test_malformed_feature_subset_falls_back_to_none(self):
        kw = mod._spec_kwargs_from_payload(
            {"feature_subset": "not-a-list"},
            challenger_name="x",
            source_ticket_id=1,
        )
        assert kw["feature_subset"] is None


# ===========================================================================
# materialize_one
# ===========================================================================


class TestMaterializeOne:
    def test_happy_path_registers_and_enqueues(self):
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _ticket(ticket_id=42, title="momentum overlay"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is False
        assert _strip_hash(outcome.challenger_name) == "hyp-42-momentum-overlay"
        assert outcome.tournament_run_ticket_id is not None
        assert len(t.registered) == 1
        spec = t.registered[0]
        assert _strip_hash(spec.name) == "hyp-42-momentum-overlay"
        assert spec.source_ticket_id == 42
        # TOURNAMENT_RUN was enqueued with linkage
        assert len(q.enqueued) == 1
        kind, payload = q.enqueued[0]
        assert kind == "TOURNAMENT_RUN"
        assert _strip_hash(payload["challenger_name"]) == "hyp-42-momentum-overlay"
        assert payload["source_hypothesis_ticket_id"] == 42
        assert payload["domain"] == "equities"
        assert payload["rounds"] == 8
        # HYPOTHESIS marked complete with linkage
        assert len(q.completed) == 1
        cid, out_dict = q.completed[0]
        assert cid == 42
        assert _strip_hash(out_dict["materialized_as_challenger"]) == "hyp-42-momentum-overlay"

    def test_unsupported_origin_skips(self):
        t = _fake_tournament()
        q = _fake_queue()
        # D1: feature_drift / alpha_decay are now SUPPORTED (anomaly arm of the
        # flywheel). Use a genuinely-unsupported origin to exercise the skip.
        outcome = mod.materialize_one(
            _ticket(origin="manual_adhoc"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason and outcome.skip_reason.startswith("unsupported_origin:")
        assert t.register_challenger.called is False
        assert q.enqueue.called is False

    def test_crypto_domain_materializes_with_v16b_parent(self):
        """Stage 3b: crypto HYPOTHESIS tickets register against
        CryptoTournament with parent_model_id=crypto_v16b."""
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _ticket(ticket_id=99, title="momentum overlay", domain="crypto"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is False
        assert _strip_hash(outcome.challenger_name) == "hyp-99-momentum-overlay"
        assert len(t.registered) == 1
        spec = t.registered[0]
        assert spec.parent_model_id == "crypto_v16b"
        # Domain leaks into the TOURNAMENT_RUN payload too
        kind, payload = q.enqueued[0]
        assert kind == "TOURNAMENT_RUN"
        assert payload["domain"] == "crypto"

    @pytest.mark.parametrize(
        "domain,expected_parent_model",
        [
            ("equities", "equities_v7"),
            ("crypto", "crypto_v16b"),
            ("nfl", "nfl_v3"),
            ("mlb", "mlb_v1"),
            ("nhl", "nhl_v1"),
            ("weather", "weather_v2"),
            ("economics", "economics_v3"),
        ],
    )
    def test_per_domain_parent_model_default(self, domain, expected_parent_model):
        """Stage 3d: every supported domain maps to its production
        model_id from the materializer's _DEFAULT_PARENT_MODEL_BY_DOMAIN."""
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _ticket(ticket_id=10, title="x", domain=domain),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is False, f"unexpected skip: {outcome.skip_reason}"
        spec = t.registered[0]
        assert spec.parent_model_id == expected_parent_model

    def test_registry_dispatch_when_no_explicit_tournament(self, monkeypatch):
        """When tournament=None, materialize_one must look up via the
        registry. We inject a fake instance via set_tournament so the
        test doesn't touch the real data/research/ JSON files."""
        from sibyl.research.tournament_registry import (
            reset_registry,
            set_tournament,
        )

        reset_registry()
        try:
            fake = _fake_tournament()
            set_tournament("equities", fake)
            q = _fake_queue()
            outcome = mod.materialize_one(
                _ticket(ticket_id=7, title="x"),
                tournament=None,  # force registry lookup
                queue=q,
                rounds=8,
                dry_run=False,
            )
            assert outcome.skipped is False
            assert len(fake.registered) == 1
        finally:
            reset_registry()

    def test_unsupported_domain_skips(self):
        # Stage 3d supports all 7 production domains; "politics" is a
        # plausible future addition and stays unsupported here.
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _ticket(domain="politics"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason and outcome.skip_reason.startswith("unsupported_domain:")
        assert t.register_challenger.called is False

    def test_dry_run_does_not_call_tournament_or_queue(self):
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _ticket(ticket_id=7, title="test"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=True,
        )
        assert outcome.skipped is False
        assert _strip_hash(outcome.challenger_name) == "hyp-7-test"
        assert outcome.tournament_run_ticket_id is None
        assert t.register_challenger.called is False
        assert q.enqueue.called is False
        assert q.complete.called is False

    def test_register_failure_skips_with_reason(self):
        t = _fake_tournament()
        t.register_challenger.side_effect = ValueError("max_active=10 reached")
        q = _fake_queue()
        outcome = mod.materialize_one(
            _ticket(ticket_id=42, title="x"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason and outcome.skip_reason.startswith("register_failed:")
        # Tournament was attempted but enqueue/complete never reached
        assert q.enqueue.called is False
        assert q.complete.called is False

    def test_enqueue_failure_skips_with_reason(self):
        t = _fake_tournament()
        q = _fake_queue()
        q.enqueue.side_effect = RuntimeError("PG down")
        outcome = mod.materialize_one(
            _ticket(ticket_id=42, title="x"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason and outcome.skip_reason.startswith("enqueue_failed:")
        assert q.complete.called is False

    def test_complete_failure_logged_but_does_not_unwind(self):
        """If complete() fails after register+enqueue, the outcome flags
        skipped (so caller knows) but we do NOT unwind the tournament
        registration or the new TOURNAMENT_RUN ticket."""
        t = _fake_tournament()
        q = _fake_queue()
        q.complete.side_effect = RuntimeError("transient PG error")
        outcome = mod.materialize_one(
            _ticket(ticket_id=42, title="x"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is True
        assert outcome.skip_reason and outcome.skip_reason.startswith("complete_failed:")
        # Still registered + enqueued — just the marker write failed
        assert len(t.registered) == 1
        assert len(q.enqueued) == 1
        assert outcome.tournament_run_ticket_id is not None


# ===========================================================================
# run() drains
# ===========================================================================


class TestRun:
    def test_drains_until_queue_empty(self):
        t = _fake_tournament()
        q = _fake_queue()
        # Three claimable, then None
        q.claim_next.side_effect = [
            _ticket(ticket_id=1, title="a"),
            _ticket(ticket_id=2, title="b"),
            None,
        ]
        outcomes = mod.run(
            tournament=t,
            queue=q,
            max_spawn=10,
            rounds=8,
            dry_run=False,
        )
        assert len(outcomes) == 2
        assert all(not o.skipped for o in outcomes)
        assert q.claim_next.call_count == 3  # two claims + one empty

    def test_respects_max_spawn(self):
        t = _fake_tournament()
        q = _fake_queue()
        q.claim_next.side_effect = [
            _ticket(ticket_id=1, title="a"),
            _ticket(ticket_id=2, title="b"),
            _ticket(ticket_id=3, title="c"),
        ]
        outcomes = mod.run(
            tournament=t,
            queue=q,
            max_spawn=2,
            rounds=8,
            dry_run=False,
        )
        assert len(outcomes) == 2

    def test_unsupported_origin_terminal_fails_not_requeued(self):
        # An unsupported-origin ticket is a PERMANENT structural mismatch:
        # terminal-fail it (retry=False) so claim_next (oldest-first) advances
        # instead of re-claiming the same ticket every drain iteration. The old
        # retry=True spun the loop on one missing-origin ticket and starved the
        # convertible backlog for days.
        t = _fake_tournament()
        q = _fake_queue()
        q.claim_next.side_effect = [
            _ticket(ticket_id=42, origin="manual_adhoc"),
            None,
        ]
        outcomes = mod.run(
            tournament=t,
            queue=q,
            max_spawn=5,
            rounds=8,
            dry_run=False,
        )
        assert len(outcomes) == 1
        assert outcomes[0].skipped is True
        assert len(q.failed) == 1
        ticket_id, _msg, retry = q.failed[0]
        assert ticket_id == 42
        assert retry is False  # terminal — not re-queued for a future claim

    def test_drain_does_not_spin_on_permanent_skip(self):
        """Regression for the loop-stall: a permanent-skip ticket must be
        terminal-failed so a re-queueing queue can't re-serve it within the
        same drain. Models a stateful queue where retry=True re-enqueues the
        oldest ticket (the real bug); the fix (retry=False) breaks the spin
        and lets the convertible ticket behind it materialize."""
        t = _fake_tournament()
        q = _fake_queue()
        bad = _ticket(ticket_id=42, origin="manual_adhoc")  # oldest → claimed first
        good = _ticket(ticket_id=43, title="ok", origin="weekly_synthesis")
        pending = [bad, good]

        def _claim(**kwargs):
            return pending.pop(0) if pending else None

        def _fail_stateful(ticket_id, error_message, retry=False):
            q.failed.append((ticket_id, error_message, retry))
            if retry:  # the buggy path re-queued the oldest ticket → infinite re-claim
                pending.insert(0, bad)

        q.claim_next.side_effect = _claim
        q.fail.side_effect = _fail_stateful

        outcomes = mod.run(tournament=t, queue=q, max_spawn=5, rounds=8, dry_run=False)
        # bad terminal-failed (retry=False) → not re-queued → good materialized
        assert q.failed and q.failed[0] == (42, q.failed[0][1], False)
        assert any(
            not o.skipped and _strip_hash(o.challenger_name) == "hyp-43-ok" for o in outcomes
        )

    def test_capacity_full_releases_and_skips_the_domain(self):
        """register_failed:max_active must RELEASE the ticket (budget-free
        requeue, no progress lost), never fail it: capacity is a not-our-fault
        stop, so it must not consume the retry budget (re-audit 2026-06-10:
        fail(retry=True) dead-lettered the oldest convertible hypothesis in ~3
        days because the converter runs daily while slots only free weekly).
        Since the 2026-10-19 unjam the drain no longer STOPS: the full domain's
        later tickets are skipped without a registration attempt, and every one
        is released at the end."""
        t = _fake_tournament()
        t.register_challenger.side_effect = ValueError(
            "max_active=10 challengers already registered (use deactivate first)"
        )
        q = _fake_queue()
        # Three claimable, all one domain: the first hits capacity, the other two are
        # skipped for the rest of the drain (no second registration attempt).
        q.claim_next.side_effect = [
            _ticket(ticket_id=1, title="a"),
            _ticket(ticket_id=2, title="b"),
            _ticket(ticket_id=3, title="c"),
            None,
        ]
        outcomes = mod.run(tournament=t, queue=q, max_spawn=10, rounds=8, dry_run=False)
        assert len(outcomes) == 3 and all(o.skipped for o in outcomes)
        assert t.register_challenger.call_count == 1
        assert [o.skip_reason.split(":", 1)[0] for o in outcomes[1:]] == [
            mod.DOMAIN_AT_CAPACITY_SKIP
        ] * 2
        # Released (budget-free), NOT failed (which would consume retry budget).
        assert [tid for tid, _ in q.released] == [1, 2, 3]
        assert all("max_active" in note for _, note in q.released)
        assert q.failed == []  # never went through fail()

    def test_invalid_spec_terminal_fails(self):
        t = _fake_tournament()
        q = _fake_queue()
        # An invalid title that ChallengerSpec rejects → invalid_spec, permanent.
        bad = _ticket(ticket_id=7, title="ok")
        q.claim_next.side_effect = [bad, None]
        # ChallengerSpec is imported locally inside materialize_one from the
        # source module, so patch it there (not on `mod`).
        with patch("sibyl.research.tournament.ChallengerSpec", side_effect=ValueError("bad name")):
            outcomes = mod.run(tournament=t, queue=q, max_spawn=5, rounds=8, dry_run=False)
        assert outcomes[0].skip_reason.startswith("invalid_spec")
        assert q.failed[0][2] is False  # terminal


class TestTitleDedup:
    def test_same_title_second_ticket_deduped(self):
        t = _fake_tournament()
        q = _fake_queue()
        first = mod.materialize_one(
            _ticket(ticket_id=1, title="Short interest squeeze"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert first.deduped is False
        assert len(t.registered) == 1
        # A different ticket with the same title → deduped, no second register.
        second = mod.materialize_one(
            _ticket(ticket_id=2, title="Short Interest Squeeze!"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert second.deduped is True
        assert second.challenger_name == first.challenger_name  # dedup → the first's name
        assert _strip_hash(second.challenger_name) == "hyp-1-short-interest-squeeze"
        assert len(t.registered) == 1  # NOT registered again
        # The duplicate ticket is completed (leaves the queue), not failed.
        assert any(cid == 2 for cid, _ in q.completed)
        assert all(fid != 2 for fid, *_ in q.failed)

    def test_dedup_matches_deactivated_challengers_too(self):
        t = _fake_tournament()
        q = _fake_queue()
        # Pre-seed a deactivated challenger with the same title slug.
        t.state.challengers["hyp-99-pe-ratio-trend"] = {"active": False}
        out = mod.materialize_one(
            _ticket(ticket_id=2, title="PE ratio trend"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert out.deduped is True
        assert out.challenger_name == "hyp-99-pe-ratio-trend"
        assert len(t.registered) == 0

    def test_empty_title_never_dedups(self):
        t = _fake_tournament()
        q = _fake_queue()
        t.state.challengers["hyp-1"] = {"active": True}  # prior empty-title fallback
        out = mod.materialize_one(
            _ticket(ticket_id=2, title=""),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        # Empty title → unique hyp-{id} name, must still materialize.
        assert out.deduped is False
        assert len(t.registered) == 1

    def test_title_slug_helpers(self):
        # title_slug now carries a full-title hash suffix; the prefix is stable
        # and the legacy form (no hash) is exposed for back-compat dedup.
        assert _strip_hash(mod.title_slug("Short Interest Squeeze!")) == "short-interest-squeeze"
        assert mod._legacy_title_slug("Short Interest Squeeze!") == "short-interest-squeeze"
        assert mod.title_slug("") == ""
        assert mod._legacy_title_slug("") == ""
        assert mod._existing_title_slug("hyp-1477-short-interest-squeeze") == (
            "short-interest-squeeze"
        )
        assert mod._existing_title_slug("hyp-99") == "hyp-99"

    def test_distinct_long_titles_not_falsely_deduped(self):
        """Two distinct hypotheses sharing a 50-char prefix must BOTH register
        (re-audit 2026-06-10 — the bare truncation silently dropped the second)."""
        t = _fake_tournament()
        q = _fake_queue()
        base = "short interest squeeze on small cap technology stocks"
        first = mod.materialize_one(
            _ticket(ticket_id=1, title=f"{base} Q1 2026"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        # Register the first under its real name so the second can see it.
        t.state.challengers[first.challenger_name] = {"active": True}
        second = mod.materialize_one(
            _ticket(ticket_id=2, title=f"{base} Q2 2026"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert first.deduped is False
        assert second.deduped is False  # NOT collapsed into the Q1 challenger
        assert first.challenger_name != second.challenger_name


# ===========================================================================
# D1: anomaly-origin HYPOTHESIS tickets (feature_drift / alpha_decay)
# ===========================================================================


def _anomaly_ticket(*, ticket_id: int, origin: str, domain: str = "equities", feature: str = ""):
    """Thin anomaly-router payload: domain + origin (+ optional drifting feature)."""
    t = MagicMock()
    t.ticket_id = ticket_id
    payload = {"origin": origin, "domain": domain}
    if feature:
        payload["feature"] = feature
    t.payload = payload
    return t


class TestAnomalyOriginMaterialization:
    """feature_drift / alpha_decay (kind=HYPOTHESIS from the anomaly router)
    must materialize into challengers instead of being dropped (D1). The thin
    payload has no title/feature_additions; _spec_kwargs_from_payload defaults
    them, so the slug falls back to hyp-{ticket_id}."""

    def test_feature_drift_materializes(self):
        """A feature_drift on a v7 feature now derives an ablation challenger
        (feature_subset = v7 − {drifting feature}) — the permissive catalog
        fixture supplies v7 = [valid_under_used_feature, momentum_volume_lifecycle]."""
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _anomaly_ticket(
                ticket_id=200, origin="feature_drift", feature="momentum_volume_lifecycle"
            ),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is False, f"unexpected skip: {outcome.skip_reason}"
        assert outcome.challenger_name == "hyp-200"
        assert outcome.tournament_run_ticket_id is not None
        assert len(t.registered) == 1
        spec = t.registered[0]
        assert spec.name == "hyp-200"
        assert spec.feature_subset == ["valid_under_used_feature"]  # ablated the drifter
        assert spec.feature_additions == []
        assert spec.source_ticket_id == 200
        kind, payload = q.enqueued[0]
        assert kind == "TOURNAMENT_RUN"
        assert payload["domain"] == "equities"

    def test_feature_drift_without_feature_is_noop(self):
        """A thin feature_drift ticket with no `feature` (or a feature not in v7)
        has nothing computable to ablate → completed as a no-op, NOT registered."""
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _anomaly_ticket(ticket_id=205, origin="feature_drift"),  # no feature
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.no_op is True
        assert outcome.skipped is False  # completed cleanly, run() must not retry
        assert t.registered == []

    def test_alpha_decay_materializes(self):
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _anomaly_ticket(ticket_id=201, origin="alpha_decay", domain="crypto"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is False, f"unexpected skip: {outcome.skip_reason}"
        assert outcome.challenger_name == "hyp-201"
        assert len(t.registered) == 1
        kind, payload = q.enqueued[0]
        assert kind == "TOURNAMENT_RUN"
        assert payload["domain"] == "crypto"

    def test_alpha_decay_materializes_equities_adds_under_used(self):
        """End-to-end: an equities alpha_decay ticket derives a feature_additions
        challenger from the next under-used feature (the permissive fixture supplies
        under_used = [valid_under_used_feature, momentum_volume_lifecycle])."""
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _anomaly_ticket(ticket_id=203, origin="alpha_decay", domain="equities"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=False,
        )
        assert outcome.skipped is False, f"unexpected skip: {outcome.skip_reason}"
        assert len(t.registered) == 1
        assert t.registered[0].feature_additions == ["valid_under_used_feature"]
        kind, payload = q.enqueued[0]
        assert kind == "TOURNAMENT_RUN"
        assert payload["domain"] == "equities"

    def test_supported_origins_guard(self):
        """Regression guard: both anomaly origins are supported; settlement_loss
        (kind=EXPLAIN) is intentionally NOT."""
        assert "feature_drift" in mod.SUPPORTED_ORIGINS
        assert "alpha_decay" in mod.SUPPORTED_ORIGINS
        assert "weekly_synthesis" in mod.SUPPORTED_ORIGINS
        assert "settlement_loss" not in mod.SUPPORTED_ORIGINS

    def test_feature_drift_dry_run_does_not_register(self):
        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(
            _anomaly_ticket(ticket_id=202, origin="feature_drift"),
            tournament=t,
            queue=q,
            rounds=8,
            dry_run=True,
        )
        assert outcome.skipped is False
        assert t.register_challenger.called is False
        assert q.enqueue.called is False


class TestRoutine08FeatureProposalClosesLoop:
    """End-to-end proof that the routine-08 fix closes the loop.

    The ``08-research-hypothesis.sh`` routine used to enqueue feature
    proposals as raw ``TOURNAMENT_RUN`` tickets with NO ``challenger_name``,
    which the tournament runner terminally fails as
    ``challenger_not_active:(missing)``. The fix re-routes them as
    ``HYPOTHESIS`` tickets carrying this materializer-shaped payload. Here we
    feed that exact payload through ``materialize_one`` and assert the loop
    now closes: a ChallengerSpec is registered AND a scoreable
    ``TOURNAMENT_RUN`` (with a ``challenger_name``) is enqueued.
    """

    @staticmethod
    def _routine08_hypothesis_payload(*, feature_name: str, ticket_id: int) -> dict:
        """Mirror the jq object the routine builds for one accepted candidate."""
        return {
            "origin": "weekly_synthesis",
            "domain": "equities",
            "title": feature_name,
            "rationale": "captures volume-confirmed momentum | ratio(volume_30d, volume_90d)",
            "feature_additions": [feature_name],
            "feature_subset": None,
            "parent_ticket": 4242,
            "source": "hypothesis",
            "source_candidate": {
                "feature_name": feature_name,
                "extractor_target_file": f"src/sibyl/domains/equities/features/{feature_name}.py",
                "formula_or_method": "ratio(volume_30d, volume_90d) * sign(ret_5d)",
                "data_dependencies": ["ohlcv_daily"],
                "originality_argument": "not covered by current pool",
                "recommend_backtest": True,
            },
        }

    def test_feature_proposal_registers_challenger_and_scoreable_run(self, monkeypatch):
        # Honest end-to-end: override the module's permissive catalog fixture with
        # the REAL oracle and use a genuinely under-used v7 feature, so this proves
        # a COMPUTABLE proposal closes the loop under PRODUCTION validation (not via
        # a force-accepted synthetic name).
        from sibyl.domains.equities.feature_catalog import (
            parent_features as real_parent_features,
        )
        from sibyl.domains.equities.feature_catalog import (
            under_used_features as real_under_used,
        )

        monkeypatch.setattr(mod, "under_used_features", real_under_used)
        monkeypatch.setattr(mod, "parent_features", real_parent_features)
        feature_name = real_under_used("models/equities_v7")[0]  # genuinely under-used

        payload = self._routine08_hypothesis_payload(feature_name=feature_name, ticket_id=88)
        ticket = MagicMock()
        ticket.ticket_id = 88
        ticket.payload = payload

        t = _fake_tournament()
        q = _fake_queue()
        outcome = mod.materialize_one(ticket, tournament=t, queue=q, rounds=8, dry_run=False)

        assert outcome.skipped is False, f"unexpected skip: {outcome.skip_reason}"
        # A real ChallengerSpec was registered (the missing piece that caused
        # challenger_not_active failures).
        assert len(t.registered) == 1
        spec = t.registered[0]
        assert spec.source_ticket_id == 88
        assert feature_name in spec.feature_additions

        # The enqueued TOURNAMENT_RUN now carries a challenger_name that
        # matches the registered challenger — so tournament_round.py can score
        # it instead of failing it as challenger_not_active:(missing).
        assert len(q.enqueued) == 1
        kind, run_payload = q.enqueued[0]
        assert kind == "TOURNAMENT_RUN"
        assert run_payload.get("challenger_name"), "TOURNAMENT_RUN must carry a challenger_name"
        assert run_payload["challenger_name"] == spec.name
        assert run_payload["challenger_name"] in t.state.challengers
        assert run_payload["domain"] == "equities"

    def test_proposal_is_not_skipped_as_unsupported_origin(self):
        """The routine's chosen origin must be in SUPPORTED_ORIGINS — else the
        re-routed HYPOTHESIS would itself be skipped and the loop stays open."""
        payload = self._routine08_hypothesis_payload(
            feature_name="volume_imbalance_ratio", ticket_id=89
        )
        assert payload["origin"] in mod.SUPPORTED_ORIGINS


class TestPaperIntakeReaderTickets:
    """2026-08-05: paper_intake HYPOTHESIS tickets belong to the Tue/Thu arxiv
    reader routine. The daily materializer must hold them claimed for the drain
    (so oldest-first claim_next can't hand them back) and release them at the
    end — never terminal-fail them (the old unsupported_origin path destroyed
    the reader's backlog every day at 04:30 before it ever ran)."""

    def test_paper_intake_released_not_failed_and_drain_continues(self):
        t = _fake_tournament()
        q = _fake_queue()
        q.claim_next.side_effect = [
            _ticket(ticket_id=50, origin="paper_intake"),
            _ticket(ticket_id=51, title="ok", origin="weekly_synthesis"),
            None,
        ]
        outcomes = mod.run(tournament=t, queue=q, max_spawn=5, rounds=8, dry_run=False)
        assert len(outcomes) == 2  # the reader ticket did NOT stop the drain
        assert outcomes[0].skipped is True
        assert outcomes[0].skip_reason.startswith("reader_ticket")
        assert all(tid != 50 for tid, *_ in q.failed)  # never terminal-failed
        assert [tid for tid, _note in q.released] == [50]  # released at drain end
        # the convertible ticket behind it still materialized
        assert outcomes[1].skipped is False

    def test_originless_ticket_still_terminal_fails(self):
        # Grandfathered behavior: an origin-LESS ticket remains a permanent
        # structural mismatch (head-of-line protection) — only the explicit
        # paper_intake stamp routes to the reader.
        t = _fake_tournament()
        q = _fake_queue()
        q.claim_next.side_effect = [_ticket(ticket_id=60, origin=""), None]
        mod.run(tournament=t, queue=q, max_spawn=5, rounds=8, dry_run=False)
        assert any(tid == 60 and retry is False for tid, _m, retry in q.failed)
        assert q.released == []


class TestPaperIntakeDryRunAndCrash:
    """Panel 2026-08-05: reader tickets must be released under --dry-run too
    (claim_next claimed them regardless), and a mid-drain exception must not
    strand them (release loop lives in a finally)."""

    def test_paper_intake_released_under_dry_run(self):
        t = _fake_tournament()
        q = _fake_queue()
        q.claim_next.side_effect = [_ticket(ticket_id=52, origin="paper_intake"), None]
        mod.run(tournament=t, queue=q, max_spawn=5, rounds=8, dry_run=True)
        assert [tid for tid, _n in q.released] == [52]
        assert all(tid != 52 for tid, *_ in q.failed)

    def test_mid_drain_exception_releases_held_reader_tickets(self):
        t = _fake_tournament()
        q = _fake_queue()
        q.claim_next.side_effect = [
            _ticket(ticket_id=53, origin="paper_intake"),
            RuntimeError("db hiccup"),
        ]
        with pytest.raises(RuntimeError):
            mod.run(tournament=t, queue=q, max_spawn=5, rounds=8, dry_run=False)
        assert [tid for tid, _n in q.released] == [53]


# ===========================================================================
# A full domain never stops the others (the unjam, 2026-10-19)
# ===========================================================================


class _StatefulQueue:
    """The research queue's claim/release semantics, in memory: ``claim_next`` hands out
    the oldest QUEUED ticket and marks it claimed; ``release`` puts it back to queued (the
    real ``UPDATE ... SET status='queued'``), so a released ticket is claimable again in
    the SAME drain; ``fail``/``complete`` are terminal."""

    def __init__(self, tickets: list[Any]) -> None:
        self.order = [t.ticket_id for t in tickets]
        self.tickets = {t.ticket_id: t for t in tickets}
        self.status = dict.fromkeys(self.order, "queued")
        self.released: list[tuple[int, str]] = []
        self.failed: list[tuple[int, str, bool]] = []
        self.completed: list[int] = []
        self.enqueued: list[tuple[str, dict]] = []
        self.claims = 0

    def claim_next(self, kinds=None, *, worker_id=None, payload_domain=None):
        self.claims += 1
        assert self.claims < 1_000, "the drain re-claims forever"
        for tid in self.order:
            if self.status[tid] == "queued":
                self.status[tid] = "claimed"
                return self.tickets[tid]
        return None

    def release(self, ticket_id, note=""):
        self.released.append((ticket_id, note))
        self.status[ticket_id] = "queued"

    def fail(self, ticket_id, error_message, retry=False):
        self.failed.append((ticket_id, error_message, retry))
        self.status[ticket_id] = "queued" if retry else "failed"

    def complete(self, ticket_id, outcome=None, **kwargs):
        self.completed.append(ticket_id)
        self.status[ticket_id] = "completed"

    def enqueue(self, kind, payload, **kwargs):
        self.enqueued.append((kind, payload))
        return 5000 + len(self.enqueued)


def _full_tournament():
    """A domain's tournament at max_active: every registration raises, as
    ``Tournament.register_challenger`` does (tournament.py)."""
    t = _fake_tournament()
    t.register_challenger.side_effect = ValueError(
        "max_active=10 challengers already registered (use deactivate first or raise the cap)"
    )
    return t


def _main(monkeypatch, queue: _StatefulQueue, tournaments: dict[str, Any], *argv: str) -> dict:
    """Drive the CLI's main() over ``queue``, with ``tournaments`` per domain."""
    import json as _json

    import sibyl.research.queue as rq
    import sibyl.research.tournament_registry as reg

    monkeypatch.setattr(rq, "ResearchQueue", lambda *a, **k: queue)
    monkeypatch.setattr(reg, "get_tournament_or_none", lambda domain: tournaments.get(domain))
    monkeypatch.setattr(sys, "argv", ["hypothesis_to_tournament.py", *argv])
    out: list[str] = []
    monkeypatch.setattr("builtins.print", lambda *a, **k: out.append(" ".join(map(str, a))))
    assert mod.main() == 0
    summary = _json.loads(out[-1])
    summary["_lines"] = out
    return summary


def test_a_full_crypto_roster_never_stops_the_equities_ticket_behind_it(monkeypatch, caplog):
    """gmk 2026-10-17..19 (rsi_hunt/understand/machinery.md): crypto at 10/10 with ticket
    2192 queued since 2026-07-11, oldest first, so every nightly drain released it and
    BROKE: 0 challengers on each of the last 3 nights, every domain blocked. Now the full
    domain is skipped for the rest of the run and the equities ticket materialises."""
    crypto_t = _full_tournament()
    eq_t = _fake_tournament()
    q = _StatefulQueue(
        [
            _ticket(ticket_id=2192, title="crypto idea", domain="crypto"),
            _ticket(ticket_id=3634, title="equities idea", domain="equities"),
        ]
    )
    with caplog.at_level("INFO"):
        summary = _main(monkeypatch, q, {"crypto": crypto_t, "equities": eq_t}, "--max-spawn", "5")
    assert summary["n_materialized"] == 1
    assert len(eq_t.registered) == 1 and q.completed == [3634]
    # The crypto ticket waits for a slot: released once, budget-free, never failed.
    assert q.released == [(2192, q.released[0][1])] and "max_active" in q.released[0][1]
    assert q.failed == [] and q.status[2192] == "queued"
    assert "crypto: 1 of 1 ticket(s) skipped, tournament at capacity" in caplog.text


def test_a_full_domains_later_tickets_never_spend_the_spawn_budget(monkeypatch, caplog):
    """Three crypto tickets ahead of one equities ticket, --max-spawn 1: the first crypto
    ticket finds the roster full; the other two are skipped WITHOUT another registration
    attempt and without spending the one spawn, so equities still materialises; all three
    crypto tickets are released at the end, none failed."""
    crypto_t = _full_tournament()
    eq_t = _fake_tournament()
    q = _StatefulQueue(
        [
            *(_ticket(ticket_id=i, title=f"crypto {i}", domain="crypto") for i in (1, 2, 3)),
            _ticket(ticket_id=4, title="equities idea", domain="equities"),
        ]
    )
    with caplog.at_level("INFO"):
        summary = _main(monkeypatch, q, {"crypto": crypto_t, "equities": eq_t}, "--max-spawn", "1")
    assert summary["n_materialized"] == 1 and q.completed == [4]
    assert crypto_t.register_challenger.call_count == 1
    assert sorted(t for t, _ in q.released) == [1, 2, 3] and q.failed == []
    assert all(q.status[t] == "queued" for t in (1, 2, 3))
    assert "crypto: 3 of 3 ticket(s) skipped, tournament at capacity" in caplog.text


def test_two_full_domains_are_each_counted(monkeypatch, caplog):
    crypto_t, nfl_t, eq_t = _full_tournament(), _full_tournament(), _fake_tournament()
    q = _StatefulQueue(
        [
            _ticket(ticket_id=1, title="c1", domain="crypto"),
            _ticket(ticket_id=2, title="n1", domain="nfl"),
            _ticket(ticket_id=3, title="c2", domain="crypto"),
            _ticket(ticket_id=4, title="e1", domain="equities"),
        ]
    )
    with caplog.at_level("INFO"):
        summary = _main(
            monkeypatch, q, {"crypto": crypto_t, "nfl": nfl_t, "equities": eq_t}, "--max-spawn", "5"
        )
    assert summary["n_materialized"] == 1 and q.completed == [4]
    assert "crypto: 2 of 2 ticket(s) skipped, tournament at capacity" in caplog.text
    assert "nfl: 1 of 1 ticket(s) skipped, tournament at capacity" in caplog.text
    assert sorted(t for t, _ in q.released) == [1, 2, 3]


def test_a_domain_with_room_keeps_its_every_ticket(monkeypatch):
    """Must-survive: no full domain, so every ticket within --max-spawn materialises and
    nothing is released (the drain is unchanged when nothing is at capacity)."""
    eq_t = _fake_tournament()
    q = _StatefulQueue(
        [_ticket(ticket_id=i, title=f"eq {i}", domain="equities") for i in (1, 2, 3)]
    )
    summary = _main(monkeypatch, q, {"equities": eq_t}, "--max-spawn", "2")
    assert summary["n_materialized"] == 2 and q.completed == [1, 2]
    assert q.released == [] and q.status[3] == "queued"


def test_a_domain_that_fills_mid_drain_counts_only_its_skipped_tickets(monkeypatch, caplog):
    """Crypto at 9 of 10: its first ticket takes the last slot, its second finds the roster
    full, its third is skipped without a try. The log is "2 of 3": X skipped of N claimed."""
    crypto_t = _fake_tournament()
    real = crypto_t.register_challenger.side_effect

    def _ninth_then_full(spec):
        if crypto_t.registered:
            raise ValueError("max_active=10 challengers already registered")
        real(spec)

    crypto_t.register_challenger.side_effect = _ninth_then_full
    q = _StatefulQueue(
        [_ticket(ticket_id=i, title=f"crypto {i}", domain="crypto") for i in (1, 2, 3)]
    )
    with caplog.at_level("INFO"):
        summary = _main(monkeypatch, q, {"crypto": crypto_t}, "--max-spawn", "5")
    assert summary["n_materialized"] == 1 and q.completed == [1]
    assert crypto_t.register_challenger.call_count == 2
    assert sorted(t for t, _ in q.released) == [2, 3]
    assert "crypto: 2 of 3 ticket(s) skipped, tournament at capacity" in caplog.text


def test_mid_drain_exception_releases_capacity_holds():
    """Adjudication r1 F6: a raise mid-drain still releases every capacity hold (the
    release loop lives in ``finally``), and none is failed."""
    t = _full_tournament()
    q = _fake_queue()
    q.claim_next.side_effect = [
        _ticket(ticket_id=61, title="a", domain="crypto"),
        _ticket(ticket_id=62, title="b", domain="crypto"),
        RuntimeError("db hiccup"),
    ]
    with pytest.raises(RuntimeError):
        mod.run(tournament=t, queue=q, max_spawn=5, rounds=8, dry_run=False)
    assert [tid for tid, _n in q.released] == [61, 62]
    assert q.failed == []
