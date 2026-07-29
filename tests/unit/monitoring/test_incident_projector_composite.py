"""Tests for :class:`sibyl.monitoring.incident_projector_composite.CompositeProjector`.

The single load-bearing property: one projector raising must NEVER stop a
sibling projector from running — in EITHER direction. A naive
``try: for p in projectors: p.project(action) / except Exception: log``
(one try wrapped around the WHOLE loop) would still call every projector
before the one that raises, but silently skip every projector AFTER it —
and because GitHubProjector is always listed first (spec §5.0), a
one-directional test ("second raises, does first still run?") would PASS
against that broken version. Both directions must be tested.
"""

from __future__ import annotations

from unittest.mock import MagicMock

from sibyl.monitoring.incident_projector_composite import CompositeProjector


def test_first_projector_raises_second_still_runs() -> None:
    first = MagicMock()
    first.project.side_effect = RuntimeError("boom")
    second = MagicMock()

    CompositeProjector([first, second]).project({"action": "open", "incident_id": 1})

    first.project.assert_called_once()
    second.project.assert_called_once()


def test_second_projector_raises_first_still_ran() -> None:
    """This is the direction a broken single-outer-try implementation would
    still pass on its own (first already ran before second's raise) — but
    it's the REQUIRED companion to the test above, and together they prove
    genuine per-item isolation, not just loop-order luck."""
    first = MagicMock()
    second = MagicMock()
    second.project.side_effect = RuntimeError("boom")

    CompositeProjector([first, second]).project({"action": "open", "incident_id": 1})

    first.project.assert_called_once()
    second.project.assert_called_once()


def test_composite_itself_never_raises() -> None:
    both_raise = [MagicMock(), MagicMock()]
    for p in both_raise:
        p.project.side_effect = RuntimeError("boom")

    # Must not raise.
    CompositeProjector(both_raise).project({"action": "open", "incident_id": 1})


def test_projectors_called_in_list_order() -> None:
    order: list[str] = []

    class Recorder:
        def __init__(self, name: str) -> None:
            self.name = name

        def project(self, action: dict) -> None:
            order.append(self.name)

    CompositeProjector([Recorder("first"), Recorder("second")]).project({"action": "open"})

    assert order == ["first", "second"]


def test_action_dict_passed_through_unmodified_to_every_projector() -> None:
    first = MagicMock()
    second = MagicMock()
    action = {"action": "recurrence", "incident_id": 7, "occurrence_count": 3}

    CompositeProjector([first, second]).project(action)

    first.project.assert_called_once_with(action)
    second.project.assert_called_once_with(action)


class _Recorder:
    """Test helper: records calls to project() without raising."""

    def __init__(self, name: str, calls: list[str]) -> None:
        self.name = name
        self.calls = calls

    def project(self, action: dict) -> None:
        self.calls.append(self.name)


class _Raiser:
    """Test helper: raises RuntimeError on project()."""

    def project(self, action: dict) -> None:
        raise RuntimeError("boom")


class TestCompositeReturn:
    """Tests for CompositeProjector's boolean return value."""

    def test_all_succeed_returns_true(self) -> None:
        calls: list[str] = []
        comp = CompositeProjector([_Recorder("a", calls), _Recorder("b", calls)])
        assert comp.project({"action": "open"}) is True

    def test_any_child_raises_returns_false_but_still_runs_rest(self) -> None:
        calls: list[str] = []
        comp = CompositeProjector([_Raiser(), _Recorder("b", calls)])
        assert comp.project({"action": "open"}) is False
        assert calls == ["b"]  # the raiser did not short-circuit the loop

    def test_last_child_raises_returns_false(self) -> None:
        calls: list[str] = []
        comp = CompositeProjector([_Recorder("a", calls), _Raiser()])
        assert comp.project({"action": "open"}) is False
        assert calls == ["a"]
