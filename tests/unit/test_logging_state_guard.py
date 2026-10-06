"""The root conftest's ``_isolate_logging_state`` hands back what a test leaked (#2446).

Every observer here is CLASS-scoped, so pytest sets it up before the function-scoped guard
and tears it down after the guard's teardown and after ``monkeypatch``'s undo: its teardown
sees the state the next test on the worker inherits. Without the guard, its asserts fail.
Each class holds one test, so xdist cannot hand a class's test to a worker without its
observer.
"""

from __future__ import annotations

import logging
import sys
import uuid

import pytest
import structlog
from _pytest.logging import LogCaptureHandler

from sibyl.log_config import configure_logging

_EXISTING = "tests.guard2446.existing"


def _own(handlers: list[logging.Handler]) -> list[logging.Handler]:
    return [h for h in handlers if not isinstance(h, LogCaptureHandler)]


def _phase(handlers: list[logging.Handler]) -> list[logging.Handler]:
    return [h for h in handlers if isinstance(h, LogCaptureHandler)]


def _state() -> dict:
    root = logging.root
    existing = logging.getLogger(_EXISTING)
    config = structlog.get_config()
    config["processors"] = list(config["processors"])
    return {
        "root": (_own(root.handlers), root.level, root.propagate, root.disabled),
        "existing": (
            list(existing.handlers),
            existing.level,
            existing.propagate,
            existing.disabled,
        ),
        "disable": logging.root.manager.disable,
        "structlog": (structlog.is_configured(), config),
    }


def _born_name() -> str:
    return f"tests.guard2446.born.{uuid.uuid4().hex}"


class _ALeakingTestLeavesNothingBehind:
    STRUCTLOG_CONFIGURED_BEFORE: bool

    @pytest.fixture(scope="class")
    def after_the_guard(self):
        prior_structlog = (structlog.is_configured(), structlog.get_config())
        structlog.reset_defaults()
        if self.STRUCTLOG_CONFIGURED_BEFORE:  # the guard must re-apply it, not reset it
            structlog.configure(processors=[structlog.processors.KeyValueRenderer()])
        logging.getLogger(_EXISTING)  # exists before the test
        before = _state()
        phase_at_setup = _phase(logging.root.handlers)
        seen: dict = {}
        yield seen
        try:
            assert seen, "the leaking test did not run"
            assert _state() == before
            # pytest attaches the SAME two capture handlers (caplog's and the report's) at
            # every phase. They are attached now, for this teardown phase, once each: the
            # restore kept them and did not add a second copy.
            assert phase_at_setup
            assert _phase(logging.root.handlers) == phase_at_setup
            leaked = seen["root_handler"]
            assert leaked.stream.closed  # capsys closed it: the #2446 hazard
            assert leaked not in logging.root.handlers
            assert logging.getLogger(seen["born"]).handlers == [seen["born_null"]]
        finally:
            if prior_structlog[0]:
                structlog.configure(**prior_structlog[1])
            else:
                structlog.reset_defaults()

    def test_a_test_that_leaks_every_kind_of_logging_state(self, after_the_guard, capsys):
        # The production call that leaked in test_nightly.py (via festina_nightly).
        configure_logging(level="DEBUG", json_output=False)
        (handler,) = _own(logging.root.handlers)
        assert handler.stream is sys.stderr  # capsys's buffer, closed at its teardown

        existing = logging.getLogger(_EXISTING)
        existing.addHandler(logging.StreamHandler())
        existing.setLevel(logging.ERROR)
        existing.propagate = False
        existing.disabled = True

        born_name = _born_name()
        born = logging.getLogger(born_name)
        null = logging.NullHandler()
        born.addHandler(logging.StreamHandler())  # on capsys's buffer: dead by teardown
        born.addHandler(null)

        logging.disable(logging.CRITICAL)
        logging.root.propagate = False
        logging.root.disabled = True
        after_the_guard.update(root_handler=handler, born=born_name, born_null=null)


class TestWithStructlogAtItsDefaults(_ALeakingTestLeavesNothingBehind):
    STRUCTLOG_CONFIGURED_BEFORE = False


class TestWithStructlogConfigured(_ALeakingTestLeavesNothingBehind):
    STRUCTLOG_CONFIGURED_BEFORE = True


class _ABornLoggerLosesOnlyItsDeadHandlers:
    """A logger first created during a test keeps a handler on an OPEN stream and loses one
    on a CLOSED stream.

    The open one may be a module's import-time handler (a module first imported inside the
    test), and that import does not run again. The closed one is the #2446 hazard: it
    raises on every later record.
    """

    OPEN: bool
    DEAD: bool

    @pytest.fixture(scope="class")
    def after_the_guard(self, tmp_path_factory):
        live = (tmp_path_factory.mktemp("guard2446") / "open.log").open("w")
        seen: dict = {"live": live}
        yield seen
        try:
            assert "born" in seen, "the test did not run"
            assert logging.getLogger(seen["born"]).handlers == seen["kept"]
            assert all(not h.stream.closed for h in seen["kept"])
            assert all(h.stream.closed for h in seen["dead"])  # capsys closed them
        finally:
            if "born" in seen:
                logging.getLogger(seen["born"]).handlers.clear()  # spare the census
            live.close()

    def test_a_logger_born_in_the_test(self, after_the_guard, capsys):
        dead = [logging.StreamHandler()] if self.DEAD else []  # on capsys's buffer
        kept = [logging.StreamHandler(after_the_guard["live"])] if self.OPEN else []
        name = _born_name()
        born = logging.getLogger(name)
        for handler in [*dead, *kept]:
            born.addHandler(handler)
        after_the_guard.update(born=name, kept=kept, dead=dead)


class TestABornLoggerKeepsAHandlerOnAnOpenStream(_ABornLoggerLosesOnlyItsDeadHandlers):
    OPEN, DEAD = True, False


class TestABornLoggerLosesAHandlerOnAClosedStream(_ABornLoggerLosesOnlyItsDeadHandlers):
    OPEN, DEAD = False, True


class TestABornLoggerWithBothKeepsOnlyTheOpenOne(_ABornLoggerLosesOnlyItsDeadHandlers):
    OPEN, DEAD = True, True


class TestAMonkeypatchUndoDoesNotBringBackADeadHandler:
    """``monkeypatch`` is undone BEFORE the guard restores (the override in tests/conftest.py).

    monkeypatch hands back the value it saw when the test patched. The sequence: configure
    logging onto the test's stream, swap the root's handler list with ``monkeypatch.setattr``,
    let ``capsys`` close the stream. Undone after the guard, monkeypatch put back the list
    that holds the dead handler, and the next test inherited it.
    """

    @pytest.fixture(scope="class")
    def after_both(self):
        logging.getLogger(_EXISTING)
        before = _state()
        root_list = logging.root.handlers
        seen: dict = {}
        yield seen
        try:
            assert seen, "the test did not run"
            assert logging.root.handlers is root_list  # monkeypatch's undo ran
            leaked = seen["root_handler"]
            assert leaked.stream.closed  # capsys closed it: the #2446 hazard
            assert leaked not in logging.root.handlers
            # Not the capture-handler check above: pytest attached this teardown phase's
            # pair to the list the test swapped in, which the undo then dropped. pytest
            # attaches the pair again at the next phase.
            assert _state() == before
        finally:
            if seen.get("root_handler") in logging.root.handlers:
                logging.root.removeHandler(seen["root_handler"])  # spare the next test

    def test_a_monkeypatched_root_handler_list(self, after_both, capsys, monkeypatch):
        configure_logging(level="DEBUG", json_output=False)
        (handler,) = _own(logging.root.handlers)
        assert handler.stream is sys.stderr  # capsys's buffer, closed at its teardown
        monkeypatch.setattr(logging.root, "handlers", [])  # saves the list holding it
        after_both.update(root_handler=handler)
