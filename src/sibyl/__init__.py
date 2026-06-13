"""Sibyl — domain-agnostic prediction market trading system."""

import logging as _logging
from importlib.metadata import PackageNotFoundError as _PackageNotFoundError
from importlib.metadata import version as _pkg_version

# Single source of truth = the installed distribution metadata (pyproject's
# version). Hardcoding this drifts silently: it sat at "0.1.0" through the
# entire v0.2–v0.4 release line, so `sibyl version` lied for months.
try:
    __version__ = _pkg_version("sibyl")
except _PackageNotFoundError:  # running from a source tree with no installed dist
    __version__ = "0.0.0+unknown"

# Quiet noisy HTTP-client loggers at import, for EVERY entrypoint — not just the
# ones that call configure_logging(). 132 scripts use bare logging.basicConfig
# (root at INFO), under which httpx logs one INFO line per request containing
# the FULL request URL — leaking the FMP apikey query-param into the journal
# and burning ~7h of journald retention on request spam (flywheel audit #7d;
# configure_logging already does this, but most scripts never call it). This is
# level-only (no handlers, no basicConfig) so it's idempotent and side-effect
# free; configure_logging sets the same WARNING level, so the two never fight.
for _noisy in ("httpx", "httpcore", "urllib3"):
    _logging.getLogger(_noisy).setLevel(_logging.WARNING)
