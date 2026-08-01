"""Learning-suite test isolation.

Seals the one Postgres write that the learning subscribers perform *outside*
their explicit ``db=None`` / ``queue=None`` opt-outs, so a unit-test run can
never write a phantom ticket to a reachable PG.

Background — the ``reconciliation_escalation`` OPS_TICKET phantom
(OPS_TICKET #1381 and a long tail of siblings: #1388 / #1393 / #1404 / #1371):

``KillSwitchInvestigatorSubscriber.handle()`` on a critical reason (e.g.
``reconciliation_escalation``) with a no-diff LLM response and no prior
playbook reaches ``_enqueue_gap_ticket`` — which, unlike every other DB touch
in the subscriber, *ignores* the constructor's ``db=None`` opt-out and news up
a fresh ``ResearchQueue()`` against the ambient ``get_db()``. In CI (no PG) the
method's fail-soft ``try/except`` swallows the connection error and the enqueue
silently no-ops, so the suite is green. But on a host with a reachable PG (a
dev box running ``docker compose up -d db``, or gmk), the no-diff *unit-test*
cases — ``handle(trip_id=221, domain="nhl")``, ``301``/crypto, ``440``/crypto
— write real ``origin=kill_switch_no_playbook`` rows. The ops→dispatch
converter then routes each phantom into an autodev session that burns on a
guaranteed no-op. The trip ids are byte-for-byte those unit-test cases.
``AnomalyToTicketSubscriber._enqueue`` has the same latent shape (lazy
``ResearchQueue()`` when constructed with ``queue=None``).

This autouse fixture neutralizes the *real* ``ResearchQueue.enqueue`` for the
whole learning suite, so the tests behave like CI regardless of DB
reachability — the same "make unit tests hermetic w.r.t. ambient state"
contract as the credential / operational-flag scrubs in the root
``tests/conftest.py``. It patches the class method, so a test that injects its
*own* mock queue (the ``research_queue=`` / ``queue=`` injection pattern) is
unaffected and can still assert the enqueue fired. No learning unit test
asserts on a real enqueue (it's a fail-soft side effect after the
``InvestigationResult`` / route decision is made), so sealing it changes no
assertion. Real-enqueue behaviour is covered at the PG-backed integration
layer, and ``@pytest.mark.integration`` tests are exempted below.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _seal_research_queue_writes(request, monkeypatch):
    """No-op the real ``ResearchQueue.enqueue`` so unit tests can't pollute a PG.

    Autouse + setup-time, mirroring the root-conftest isolation fixtures: runs
    before the test body, so a test that injects a mock queue (which this never
    touches) or genuinely needs the real enqueue (mark it ``integration``) wins.
    Returns ``None`` — matching the green-CI "queue unavailable, write dropped"
    outcome that existing call sites already tolerate.
    """
    if request.node.get_closest_marker("integration") is not None:
        return
    # Imported lazily so collection of this subtree never eagerly pulls the
    # research package (and so the patch targets the canonical class object).
    from sibyl.research.queue import ResearchQueue

    monkeypatch.setattr(
        ResearchQueue,
        "enqueue",
        lambda self, kind, payload, **kwargs: None,
    )


# NOTE (2026-07-30): a `_seal_sibling_ambient_writes` fixture lived here,
# duplicating LessonsStore.write + ChatActions.request* seals that the ROOT
# tests/conftest.py now applies to every test. It was removed rather than kept
# in sync: two fail-soft boundaries of differing width is a defect pattern, not
# redundancy — the root seal raises for the id-returning ChatActions methods
# (a None crashed a `%d` log call), while this one returned None, so whichever
# fixture happened to win would silently decide the semantics. One boundary.
