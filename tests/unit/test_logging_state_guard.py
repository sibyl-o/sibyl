"""The root conftest's ``_isolate_logging_state`` hands back what a test leaked (#2446).

The observer is CLASS-scoped, so pytest sets it up before the function-scoped guard and
tears it down after the guard's teardown: its teardown sees the state the guard handed
back, which is what the next test on the worker inherits. Without the guard, its asserts
fail.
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
    existing = logging.getLogger(_EXISTING)
    config = structlog.get_config()
    config["processors"] = list(config["processors"])
    return {
        "root_handlers": _own(logging.root.handlers),
        "root_level": logging.root.level,
        "existing": (
            list(existing.handlers),
            existing.level,
            existing.propagate,
            existing.disabled,
        ),
        "disable": logging.root.manager.disable,
        "structlog": (structlog.is_configured(), config),
    }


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
        phase_at_setup = len(_phase(logging.root.handlers))
        seen: dict = {}
        yield seen
        try:
            assert seen, "the leaking test did not run"
            assert _state() == before
            # pytest's teardown pair is still attached, and no stale setup pair came back.
            assert len(_phase(logging.root.handlers)) == phase_at_setup > 0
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

        born_name = f"tests.guard2446.born.{uuid.uuid4().hex}"
        born = logging.getLogger(born_name)
        null = logging.NullHandler()
        born.addHandler(logging.StreamHandler())
        born.addHandler(null)

        logging.disable(logging.CRITICAL)
        after_the_guard.update(root_handler=handler, born=born_name, born_null=null)


class TestWithStructlogAtItsDefaults(_ALeakingTestLeavesNothingBehind):
    STRUCTLOG_CONFIGURED_BEFORE = False


class TestWithStructlogConfigured(_ALeakingTestLeavesNothingBehind):
    STRUCTLOG_CONFIGURED_BEFORE = True
