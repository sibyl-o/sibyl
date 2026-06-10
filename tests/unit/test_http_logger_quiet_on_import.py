"""Importing sibyl must quiet the noisy HTTP-client loggers (flywheel audit #7d).

132 scripts use bare logging.basicConfig (root=INFO); under that, httpx logs the
full request URL at INFO — leaking the FMP apikey into the journal and burning
journald retention. Setting these loggers to WARNING at package import covers
every entrypoint, not just the ones that call configure_logging.
"""

from __future__ import annotations

import logging


def test_http_loggers_are_warning_after_import():
    import sibyl  # noqa: F401 — import side effect under test

    for name in ("httpx", "httpcore", "urllib3"):
        assert logging.getLogger(name).level == logging.WARNING, name


def test_httpx_info_suppressed_under_basicconfig(caplog):
    """Even with the root logger at INFO (the bare-basicConfig case), an httpx
    INFO record must not propagate — that's the apikey-leak path."""
    import sibyl  # noqa: F401

    logging.getLogger().setLevel(logging.INFO)
    with caplog.at_level(logging.INFO):
        logging.getLogger("httpx").info("HTTP Request: GET https://fmp/api?apikey=SECRET")
    assert not any("SECRET" in r.getMessage() for r in caplog.records)
