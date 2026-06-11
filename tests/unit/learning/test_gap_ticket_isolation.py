"""Regression guard for the ``reconciliation_escalation`` OPS_TICKET phantom.

Pins the root cause of OPS_TICKET #1381 (and siblings #1388 / #1393 / #1404 /
#1371): a kill-switch-investigator unit test driving the no-diff / no-playbook
path writes a real ``origin=kill_switch_no_playbook`` row to a reachable PG
because ``_enqueue_gap_ticket`` news up a real ``ResearchQueue()`` that ignores
the subscriber's ``db=None`` opt-out. The fix is the autouse
``_seal_research_queue_writes`` fixture in ``tests/unit/learning/conftest.py``;
these tests prove (a) the no-diff path carries the exact #1381 signature and
(b) the seal neutralizes the real enqueue. Both are hermetic — they never touch
a DB regardless of whether one is reachable.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from sibyl.learning.kill_switch_investigator import KillSwitchInvestigatorSubscriber


@pytest.fixture
def rules_repo(tmp_path: Path) -> Path:
    """A repo dir carrying only the rule files the prompt builder reads.

    The no-diff path never shells out to ``git`` (that's the patch-apply path),
    so no ``git init`` is needed — only ``.claude/rules/{risk,kalshi-betting}.md``.
    """
    rules = tmp_path / "repo" / ".claude" / "rules"
    rules.mkdir(parents=True)
    (rules / "risk.md").write_text("# Risk\n- never bypass\n")
    (rules / "kalshi-betting.md").write_text("# Kalshi\n- dedup\n")
    return tmp_path / "repo"


def _no_diff_subscriber(repo: Path, artifact_dir: Path) -> KillSwitchInvestigatorSubscriber:
    """A subscriber wired for the no-diff path: db opt-out, no real subprocess."""
    return KillSwitchInvestigatorSubscriber(
        repo_dir=repo,
        artifact_dir=artifact_dir,
        audit_jsonl_path=repo / "missing-audit.jsonl",
        trade_log_path=repo / "missing-trades.jsonl",
        llm_caller=MagicMock(return_value=("no diff\n", "claude")),
        subprocess_runner=MagicMock(
            return_value=subprocess.CompletedProcess([], 0, stdout="", stderr="")
        ),
        db=None,  # explicit opt-out → no packet PG lookup
        telegram_lib_path=str(repo / "nope.sh"),  # missing → telegram no-op
    )


# The exact OPS_TICKET #1381 trip: nhl + reconciliation_escalation + trip 221,
# byte-for-byte the unit-test case that produced the phantom.
_PHANTOM_PAYLOAD = {
    "reason": "reconciliation_escalation",
    "value": 3.0,
    "threshold": 3.0,
    "trace_id": "trace0001",
}


def test_no_diff_path_carries_phantom_signature(tmp_path, rules_repo, monkeypatch):
    """handle() on the #1381 trip reaches the gap-ticket enqueue with the exact
    ``origin=kill_switch_no_playbook`` payload that becomes OPS_TICKET #1381.

    Hermetic: an in-test recorder stands in for ``ResearchQueue.enqueue`` (it
    never writes) and the playbook lookup is forced empty (the "no prior
    playbook" condition #1381 names), so this characterizes the leak
    deterministically without polluting a PG.
    """
    import sibyl.research.queue as rq_mod

    artifact_dir = tmp_path / "artifacts"
    artifact_dir.mkdir()

    # "no prior playbook" — the #1381 precondition; also makes the test
    # independent of any populated dev/gmk playbook store.
    monkeypatch.setattr(
        "sibyl.learning.playbook_store.lookup_by_signature",
        lambda *a, **k: [],
    )
    # Pure recorder, overriding the conftest seal for this test only so we can
    # inspect the emitted payload. __init__ stubbed so construction never calls
    # get_db(); returns a fake ticket id like the real ``enqueue``.
    writes: list[tuple[str, dict]] = []
    monkeypatch.setattr(rq_mod.ResearchQueue, "__init__", lambda self: None)
    monkeypatch.setattr(
        rq_mod.ResearchQueue,
        "enqueue",
        lambda self, kind, payload, **kw: writes.append((kind, payload)) or 1,
    )

    sub = _no_diff_subscriber(rules_repo, artifact_dir)
    result = sub.handle(trip_id=221, payload=dict(_PHANTOM_PAYLOAD), domain="nhl")

    assert result.status == "investigation_only"
    assert len(writes) == 1, writes
    kind, payload = writes[0]
    assert kind == "OPS_TICKET"
    assert payload["origin"] == "kill_switch_no_playbook"
    assert payload["reason"] == "reconciliation_escalation"
    assert payload["domain"] == "nhl"
    assert payload["trip_id"] == 221


def test_conftest_seal_neutralizes_real_enqueue():
    """The autouse learning-suite seal makes the real ``ResearchQueue.enqueue``
    a no-op that opens no DB transaction — the actual fix for the #1381 phantom.

    Fails loudly if the ``tests/unit/learning/conftest.py`` seal regresses: the
    real method would reach ``self._db.transaction()`` and the tripwire fires.
    Hermetic — ``self._db`` is a Mock, so no real PG is ever touched.
    """
    import sibyl.research.queue as rq_mod

    rq = rq_mod.ResearchQueue.__new__(rq_mod.ResearchQueue)
    tripwire = MagicMock()
    tripwire.transaction.side_effect = AssertionError(
        "learning conftest seal regressed: real ResearchQueue.enqueue reached a "
        "DB transaction — a unit test would write a phantom OPS_TICKET to a "
        "reachable PG (the reconciliation_escalation phantom, OPS_TICKET #1381)"
    )
    rq._db = tripwire

    assert rq.enqueue("OPS_TICKET", {"origin": "kill_switch_no_playbook"}) is None
    tripwire.transaction.assert_not_called()
