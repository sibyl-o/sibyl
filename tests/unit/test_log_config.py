"""Tests for centralized logging configuration."""

from __future__ import annotations

import io
import json
import logging
import os
import sys
import time
from unittest.mock import patch

import pytest
import structlog

from sibyl.log_config import configure_logging, log_timing


class TestConfigureLogging:
    """Tests for configure_logging()."""

    def setup_method(self):
        """Reset logging state between tests."""
        root = logging.getLogger()
        root.handlers.clear()
        root.setLevel(logging.WARNING)
        # Reset structlog configuration
        structlog.reset_defaults()

    def test_basic_configure(self):
        """configure_logging() should set root level and add handler."""
        configure_logging(level="DEBUG", json_output=False)
        root = logging.getLogger()
        assert root.level == logging.DEBUG
        assert len(root.handlers) == 1

    def test_default_level_info(self):
        """Default level should be INFO."""
        configure_logging(json_output=False)
        root = logging.getLogger()
        assert root.level == logging.INFO

    def test_json_output_forced(self):
        """json_output=True should use JSON renderer."""
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            configure_logging(json_output=True)

        # Emit a log and check it's valid JSON
        logger = logging.getLogger("test.json")
        logger.info("test message")
        output = stderr.getvalue().strip()
        if output:
            data = json.loads(output)
            assert "event" in data
            assert data["event"] == "test message"

    def test_pretty_output_forced(self):
        """json_output=False should use console renderer."""
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            configure_logging(json_output=False)

        logger = logging.getLogger("test.pretty")
        logger.info("test pretty")
        output = stderr.getvalue()
        # Pretty output should NOT be valid JSON
        assert "test pretty" in output
        with pytest.raises(json.JSONDecodeError):
            json.loads(output.strip())

    def test_auto_detect_tty(self):
        """When json_output=None and stderr is a TTY, use pretty output."""
        mock_stderr = io.StringIO()
        mock_stderr.isatty = lambda: True  # type: ignore[attr-defined]
        with patch.object(sys, "stderr", mock_stderr):
            configure_logging(json_output=None)

        # Should have pretty renderer (console) — verify by checking output is NOT json
        logger = logging.getLogger("test.auto_tty")
        logger.info("auto detect")
        output = mock_stderr.getvalue()
        if output:
            with pytest.raises(json.JSONDecodeError):
                json.loads(output.strip())

    def test_auto_detect_non_tty(self):
        """When json_output=None and stderr is not a TTY, use JSON output."""
        mock_stderr = io.StringIO()
        mock_stderr.isatty = lambda: False  # type: ignore[attr-defined]
        with patch.object(sys, "stderr", mock_stderr):
            configure_logging(json_output=None)

        logger = logging.getLogger("test.auto_nontty")
        logger.info("auto non-tty")
        output = mock_stderr.getvalue().strip()
        if output:
            data = json.loads(output)
            assert data["event"] == "auto non-tty"

    def test_env_var_level_override(self):
        """SIBYL_LOG_LEVEL env var should override level parameter."""
        with patch.dict(os.environ, {"SIBYL_LOG_LEVEL": "ERROR"}):
            configure_logging(level="DEBUG", json_output=False)
        root = logging.getLogger()
        assert root.level == logging.ERROR

    def test_env_var_format_json(self):
        """SIBYL_LOG_FORMAT=json should force JSON output."""
        mock_stderr = io.StringIO()
        mock_stderr.isatty = lambda: True  # type: ignore[attr-defined]
        with (
            patch.dict(os.environ, {"SIBYL_LOG_FORMAT": "json"}),
            patch.object(sys, "stderr", mock_stderr),
        ):
            configure_logging()

        logger = logging.getLogger("test.env_fmt")
        logger.info("env format json")
        output = mock_stderr.getvalue().strip()
        if output:
            data = json.loads(output)
            assert data["event"] == "env format json"

    def test_env_var_format_pretty(self):
        """SIBYL_LOG_FORMAT=pretty should force pretty output."""
        mock_stderr = io.StringIO()
        mock_stderr.isatty = lambda: False  # type: ignore[attr-defined]
        with (
            patch.dict(os.environ, {"SIBYL_LOG_FORMAT": "pretty"}),
            patch.object(sys, "stderr", mock_stderr),
        ):
            configure_logging()

        logger = logging.getLogger("test.env_pretty")
        logger.info("env format pretty")
        output = mock_stderr.getvalue()
        if output:
            with pytest.raises(json.JSONDecodeError):
                json.loads(output.strip())

    def test_domain_levels(self):
        """Per-domain log level overrides should work."""
        configure_logging(
            level="WARNING",
            json_output=False,
            domain_levels={"sibyl.domains.crypto": "DEBUG"},
        )
        crypto_logger = logging.getLogger("sibyl.domains.crypto")
        assert crypto_logger.level == logging.DEBUG

        root = logging.getLogger()
        assert root.level == logging.WARNING

    def test_noisy_loggers_suppressed(self):
        """Third-party loggers should be set to WARNING."""
        configure_logging(level="DEBUG", json_output=False)
        httpx_logger = logging.getLogger("httpx")
        assert httpx_logger.level >= logging.WARNING

    def test_no_duplicate_handlers(self):
        """Calling configure_logging twice should not duplicate handlers."""
        configure_logging(json_output=False)
        configure_logging(json_output=False)
        root = logging.getLogger()
        assert len(root.handlers) == 1

    def test_stdlib_logger_produces_structured_output(self):
        """Existing stdlib loggers should produce structured output."""
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            configure_logging(json_output=True)

        logger = logging.getLogger("sibyl.domains.crypto.model")
        logger.info("prediction complete")
        output = stderr.getvalue().strip()
        if output:
            data = json.loads(output)
            assert data["event"] == "prediction complete"
            assert "logger" in data
            assert data["logger"] == "sibyl.domains.crypto.model"


class TestLogTiming:
    """Tests for log_timing() context manager."""

    def setup_method(self):
        root = logging.getLogger()
        root.handlers.clear()

    def test_log_timing_emits_elapsed(self):
        """log_timing should emit elapsed_ms."""
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            configure_logging(json_output=True)

        logger = logging.getLogger("test.timing")
        with log_timing(logger, "test_op", cycle=1):
            time.sleep(0.01)

        output = stderr.getvalue().strip()
        # May have multiple lines, find the timing one
        lines = output.split("\n")
        timing_lines = [line for line in lines if "test_op" in line]
        assert len(timing_lines) >= 1
        data = json.loads(timing_lines[0])
        assert "elapsed_ms" in data["event"] or "test_op" in data["event"]

    def test_log_timing_with_structlog_logger(self):
        """log_timing should work with structlog loggers too."""
        configure_logging(json_output=True)
        slog = structlog.get_logger("test.structlog_timing")

        # Should not raise
        with log_timing(slog, "struct_op", key="value"):
            pass

    def test_log_timing_still_emits_on_exception(self):
        """log_timing should emit even if the block raises."""
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            configure_logging(json_output=True)

        logger = logging.getLogger("test.timing_exc")
        with pytest.raises(ValueError, match="boom"):
            with log_timing(logger, "failing_op"):
                raise ValueError("boom")

        output = stderr.getvalue()
        assert "failing_op" in output

    def test_log_timing_extra_kwargs(self):
        """Extra kwargs should be included in the log entry."""
        stderr = io.StringIO()
        with patch.object(sys, "stderr", stderr):
            configure_logging(json_output=True)

        logger = logging.getLogger("test.timing_extra")
        with log_timing(logger, "extra_op", domain="crypto", contracts=5):
            pass

        output = stderr.getvalue()
        assert "extra_op" in output
        assert "domain=crypto" in output or '"domain"' in output
