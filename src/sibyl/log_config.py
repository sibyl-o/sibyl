"""
Centralized logging configuration for Sibyl.

Configures both structlog and stdlib logging with a unified processor chain.
All 145+ existing ``logging.getLogger(__name__)`` calls produce structured
output with zero code changes via structlog's ``ProcessorFormatter``.

Named ``log_config.py`` (not ``logging.py``) to avoid shadowing stdlib.

Usage::

    from sibyl.log_config import configure_logging, log_timing

    configure_logging(level="INFO")            # TTY auto-detect
    configure_logging(json_output=True)        # Force JSON (systemd)

    with log_timing(logger, "poll_cycle", cycle=42):
        await self._poll_cycle()
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import structlog


def configure_logging(
    *,
    level: str = "INFO",
    json_output: bool | None = None,
    log_dir: str = "",
    domain_levels: dict[str, str] | None = None,
) -> None:
    """Configure structured logging for the entire process.

    Call once at CLI entry, before any trading logic runs.

    Args:
        level: Root log level (DEBUG, INFO, WARNING, ERROR, CRITICAL).
        json_output: Force JSON (True) or pretty console (False).
                     None = auto-detect from ``SIBYL_LOG_FORMAT`` env var,
                     then ``sys.stderr.isatty()``.
        log_dir: Directory for JSONL file output.  When non-empty a
                 ``RotatingFileHandler`` writes machine-readable JSON to
                 ``{log_dir}/sibyl.jsonl`` (50 MB rotation, 10 backups).
        domain_levels: Per-logger level overrides, e.g.
                       ``{"sibyl.domains.crypto": "DEBUG"}``.
    """
    # Resolve output format
    if json_output is None:
        env_fmt = os.environ.get("SIBYL_LOG_FORMAT", "").lower()
        if env_fmt == "json":
            json_output = True
        elif env_fmt in ("pretty", "console", "text"):
            json_output = False
        else:
            json_output = not sys.stderr.isatty()

    # Resolve log level (env override)
    env_level = os.environ.get("SIBYL_LOG_LEVEL", "").upper()
    if env_level:
        level = env_level
    numeric_level = getattr(logging, level.upper(), logging.INFO)

    # Shared processors applied to ALL log events (structlog + stdlib)
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.stdlib.ExtraAdder(),  # Merge stdlib extra={} into event dict
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.UnicodeDecoder(),
    ]

    if json_output:
        renderer: structlog.types.Processor = structlog.processors.JSONRenderer()
    else:
        renderer = structlog.dev.ConsoleRenderer()

    # Configure structlog (for code that uses structlog.get_logger())
    structlog.configure(
        processors=[
            *shared_processors,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=True,
    )

    # Configure stdlib root logger with ProcessorFormatter
    # This wraps ALL existing getLogger(__name__) calls
    formatter = structlog.stdlib.ProcessorFormatter(
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
        ],
        foreign_pre_chain=shared_processors,
    )

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    # Remove existing handlers to avoid duplicate output
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(numeric_level)

    # Persistent JSONL file handler (machine-readable, for LogQueryEngine)
    if log_dir:
        log_path = Path(log_dir)
        log_path.mkdir(parents=True, exist_ok=True)
        file_handler = logging.handlers.RotatingFileHandler(
            log_path / "sibyl.jsonl",
            maxBytes=50 * 1024 * 1024,  # 50 MB
            backupCount=10,
        )
        json_formatter = structlog.stdlib.ProcessorFormatter(
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                structlog.processors.JSONRenderer(),
            ],
            foreign_pre_chain=shared_processors,
        )
        file_handler.setFormatter(json_formatter)
        root.addHandler(file_handler)

    # Per-domain level overrides
    if domain_levels:
        for logger_name, logger_level in domain_levels.items():
            domain_numeric = getattr(logging, logger_level.upper(), numeric_level)
            logging.getLogger(logger_name).setLevel(domain_numeric)

    # Suppress noisy third-party loggers
    for noisy in (
        "httpx",
        "httpcore",
        "websockets",
        "hpack",
        "urllib3",
        "pandas",
        "numpy",
        "numba",
        "matplotlib",
        "PIL",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    # Initialize Sentry error reporting. No-op unless SENTRY_DSN is set.
    # Imported lazily and fail-soft so observability can never break logging
    # setup for a trading daemon.
    try:
        from sibyl.observability import init_sentry

        init_sentry()
    except Exception:  # pragma: no cover - defensive
        logging.getLogger(__name__).warning("sentry init skipped", exc_info=True)


@contextmanager
def log_timing(
    logger: Any,
    event: str,
    *,
    level: str = "info",
    **extra: Any,
) -> Generator[None, None, None]:
    """Context manager that logs elapsed time for an operation.

    Works with both structlog and stdlib loggers.

    Usage::

        with log_timing(logger, "poll_cycle", cycle=42):
            await self._poll_cycle()
        # Emits: {"event": "poll_cycle", "cycle": 42, "elapsed_ms": 127.3}

    Args:
        logger: A structlog or stdlib logger instance.
        event: Event name for the log entry.
        level: Log level (default "info").
        **extra: Additional key-value pairs to include.
    """
    t0 = time.monotonic()
    try:
        yield
    finally:
        elapsed_ms = (time.monotonic() - t0) * 1000.0

        # Build the message / kwargs
        log_fn = getattr(logger, level, None) or logger.info
        if hasattr(logger, "bind"):
            # structlog logger
            log_fn(event, elapsed_ms=round(elapsed_ms, 1), **extra)
        else:
            # stdlib logger — put extras in the message
            log_fn(
                "%s elapsed_ms=%.1f %s",
                event,
                elapsed_ms,
                " ".join(f"{k}={v}" for k, v in extra.items()) if extra else "",
            )
