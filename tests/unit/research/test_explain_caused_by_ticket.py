"""EXPLAIN consumer links its completion lesson to the ticket (flywheel audit #7).

caused_by_ticket_id is the FK PlaybookStore's diagnose→fix→verify distillation
joins on; without it every EXPLAIN completion lesson was an orphan and the
playbook table stayed empty forever.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.research.explain_consumer import _act_on_verdict


def _verdict() -> dict:
    return {
        "root_cause": "model overconfident on tail bracket",
        "contributing_factors": ["thin liquidity"],
        "proposed_features": [],
        "is_recurring": True,
        "confidence": 0.8,
    }


def test_completion_lesson_sets_caused_by_ticket_id():
    store = MagicMock()
    store.write.return_value = 555
    queue = MagicMock()
    _act_on_verdict(
        ticket_id=1529,
        payload={"contract_id": "KXCPI-26MAR-T3.3", "domain": "economics"},
        verdict=_verdict(),
        prior=[],
        queue=queue,
        store=store,
        dry_run=False,
    )
    kwargs = store.write.call_args.kwargs
    assert kwargs["caused_by_ticket_id"] == 1529
    # And the ticket is completed with the lesson id linked.
    queue.complete.assert_called_once()
    assert queue.complete.call_args.kwargs["outcome"]["lesson_id"] == 555


def test_dry_run_writes_nothing():
    store = MagicMock()
    queue = MagicMock()
    out = _act_on_verdict(
        ticket_id=1,
        payload={"contract_id": "X", "domain": "crypto"},
        verdict=_verdict(),
        prior=[],
        queue=queue,
        store=store,
        dry_run=True,
    )
    store.write.assert_not_called()
    queue.complete.assert_not_called()
    assert out.startswith("[dry-run]")
