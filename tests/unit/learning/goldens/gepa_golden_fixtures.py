"""Shared fixed inputs for the GEPA prompt-hoist goldens.

Used by BOTH the one-shot capture script and the pin tests — a drifted
input would silently invalidate the byte-identity proof, so there is
exactly one definition of each.
"""

from __future__ import annotations

import tempfile
from pathlib import Path

KSI_PACKET = {
    "trip_id": 42,
    "reason": "daily_loss",
    "domain": "crypto",
    "detail": "golden fixture packet",
}

KSI_PLAYBOOK = {
    "title": "Clear the stale latch",
    "success_score": 0.75,
    "times_succeeded": 3,
    "times_applied": 4,
    "steps": [
        {"phase": "diagnose", "text": "read the checkpoint"},
        {"phase": "fix", "text": "clear kill_switch_state"},
        {"phase": "verify", "text": "one clean cycle"},
    ],
}

DISTILL_MEMBERS = [
    {
        "trigger_kind": "kill_switch",
        "signature": "sig:test",
        "resolution": "restart after clearing latch",
        "evidence": "kill_switch:42",
    }
]

RISK_RULES_FIXTURE = "RISK RULES FIXTURE\n"
KALSHI_RULES_FIXTURE = "KALSHI RULES FIXTURE\n"


def make_subscriber():
    """A KillSwitchInvestigatorSubscriber with fixed rules files and no DB.

    Returns (subscriber, tmpdir_handle) — hold the handle so the tempdir
    survives for the subscriber's lifetime.
    """
    from sibyl.learning.kill_switch_investigator import KillSwitchInvestigatorSubscriber

    tmp = tempfile.TemporaryDirectory()
    repo = Path(tmp.name)
    rules = repo / ".claude" / "rules"
    rules.mkdir(parents=True)
    (rules / "risk.md").write_text(RISK_RULES_FIXTURE)
    (rules / "kalshi-betting.md").write_text(KALSHI_RULES_FIXTURE)
    sub = KillSwitchInvestigatorSubscriber(
        repo_dir=repo,
        artifact_dir=repo / "artifacts",
        audit_jsonl_path=repo / "audit.jsonl",
        trade_log_path=repo / "trades.jsonl",
        llm_caller=lambda prompt: (None, "none"),
        db=None,
        chat_actions=None,
        telegram_lib_path=str(repo / "missing.sh"),
    )
    return sub, tmp
