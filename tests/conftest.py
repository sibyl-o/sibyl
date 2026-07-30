"""Root conftest — sets test-mode defaults before any test imports.

SIBYL_TEST_MODE=1 reduces XGBoost hyperparameters (n_estimators=10, max_depth=3)
so trainer tests verify code paths in seconds instead of minutes.

Native thread pools (OpenMP / OpenBLAS / MKL / NumExpr) are forced to a single
thread to stop XGBoost/sklearn oversubscription from crashing pytest-xdist
workers — see the thread-cap block below for why this is assignment, not
setdefault.

Override SIBYL_TEST_MODE with: SIBYL_TEST_MODE=0 uv run pytest ... -n0
"""

import os
import sys

import pytest

os.environ.setdefault("SIBYL_TEST_MODE", "1")
os.environ.setdefault("SIBYL_AUTH_DISABLED", "1")

# Force every native thread pool to one thread — *assignment, not setdefault*.
# The unit suite runs under pytest-xdist `-n 4` (pyproject addopts), and the
# dispatch-worker environment that invokes `just pre-push` exports
# OMP_NUM_THREADS=8 / OPENBLAS_NUM_THREADS=8 / MKL_NUM_THREADS=8 /
# NUMEXPR_MAX_THREADS=8. With setdefault those pre-set values won, so each of the
# 4 workers ran XGBoost/sklearn fits at 8 threads = 32 threads on 8 cores; the
# oversubscription crashed xdist workers (execnet IOError) non-deterministically
# — a different model-fitting learning test went red each run. The controller
# sets these before xdist spawns workers, so the workers inherit the capped env.
# TEST_MODE models are tiny, so single-threaded fits are also faster here.
for _thread_var in (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "NUMEXPR_MAX_THREADS",
    "VECLIB_MAXIMUM_THREADS",
):
    os.environ[_thread_var] = "1"


# External-service credentials that gate *network* dispatch. The unit suite runs
# with `--disable-socket`, so any of these present in the ambient environment
# (a developer's shell, or a CI runner's /etc/sibyl/env) can route code down a
# real-network branch that the socket guard then blocks — a deterministic,
# env-dependent failure that masquerades as a flake. The canonical case: a real
# FINNHUB_API_KEY routed equities `_ingest_fundamentals` to the Finnhub HTTP path
# instead of the documented FMP fallback (it "passed in isolation" only when an
# addopts override dropped --disable-socket and the live API answered).
#
# This list is deliberately scoped to *external* data / broker / LLM API
# credentials. Internal infra (DB_PASSWORD, SIBYL_DASHBOARD_*, SIBYL_AUTH_*) is
# intentionally NOT scrubbed — auth/db/dashboard unit tests read those.
_EXTERNAL_CREDENTIAL_ENV_VARS = frozenset(
    {
        # Equities / macro data providers
        "FINNHUB_API_KEY",
        "FMP_API_KEY",
        "POLYGON_API_KEY",
        "FRED_API_KEY",
        "BLS_API_KEY",
        "UNUSUAL_WHALES_API_KEY",
        "UW_API_KEY",
        "ODDS_API_KEY",
        # Crypto data
        "COINMETRICS_API_KEY",
        "CRYPTOQUANT_API_KEY",
        "DATALASTIC_API_KEY",
        "CRYPTOCOMPARE_API_KEY",  # crypto news/sentiment (#1435 leak class)
        # Brokers / exchanges
        "ALPACA_API_KEY",
        "ALPACA_API_SECRET",
        "ALPACA_SECRET_KEY",
        "APCA_API_SECRET_KEY",
        "KRAKEN_API_KEY",
        "KRAKEN_API_SECRET",
        "BYBIT_API_KEY",
        "BYBIT_API_SECRET",
        "KALSHI_PRIVATE_KEY",
        "KALSHI_KEY_ID",
        "POLYMARKET_API_KEY",
        "POLYMARKET_API_SECRET",
        "POLYMARKET_PASSPHRASE",
        "POLYMARKET_ADDRESS",
        "PUBLIC_API_SECRET",
        "PUBLIC_ACCOUNT_ID",
        # LLMs
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        # Notifications (Slack / Telegram bots dispatch real network calls too)
        "SLACK_BOT_TOKEN",
        "SLACK_APP_TOKEN",
        "SLACK_SIGNING_SECRET",
        "SLACK_WEBHOOK_URL",
        "TELEGRAM_BOT_TOKEN",
        "TELEGRAM_USER_ID",
        "SIBYL_TELEGRAM_USER_ID",  # telegram_sender._resolve_chat_id reads this too
    }
)


# File-based credential fallbacks bypass the env scrub above. A resolver that,
# on a cache miss, falls back to reading a config file (e.g.
# ``telegram_sender._resolve_token`` → ``~/.openclaw/openclaw.json``, PR #674)
# re-imports the very credential we just deleted from the env — because that
# file is present on the self-hosted runners even when the env var is not. The
# 2026-06-03 red-main: ``test_returns_error_when_token_missing`` deleted
# ``TELEGRAM_BOT_TOKEN``, the resolver then read the runner's real OpenClaw
# token, the "missing token" guard never tripped, and the code dispatched a live
# POST to api.telegram.org → ``--disable-socket`` blocked it → SocketBlockedError.
#
# Point any such fallback at a path that cannot exist so "no env var" genuinely
# means "no credential". Keyed by import path → attribute so a module is only
# touched when a test actually imported it (no eager imports, no coupling).
_FILE_CREDENTIAL_FALLBACK_ATTRS = (("sibyl.chat_ops.telegram_sender", "_OPENCLAW_CONFIG"),)
_NONEXISTENT_CONFIG = "/nonexistent/sibyl-test/file-credential-fallback.json"


@pytest.fixture(autouse=True)
def _scrub_external_credentials(request, monkeypatch):
    """Make unit tests hermetic w.r.t. ambient external-service credentials.

    Runs for every test (autouse) at setup, before any explicitly-requested
    fixture and before the test body — so a test that needs a key can still set
    it via its own ``monkeypatch.setenv`` (which runs afterward and wins).

    Skipped for ``@pytest.mark.integration`` tests, which legitimately hit real
    APIs and need the credentials. (Integration runs clear the default
    ``-m 'not integration'`` addopts via ``-o "addopts="``.)
    """
    if request.node.get_closest_marker("integration") is not None:
        return
    for var in _EXTERNAL_CREDENTIAL_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    # Seal file-based credential fallbacks too (see _FILE_CREDENTIAL_FALLBACK_ATTRS).
    # Only modules a test already imported are in sys.modules; we never import them
    # here. A test that wants to exercise the fallback monkeypatches the same attr
    # in its body, which runs after this fixture and so wins.
    for mod_path, attr in _FILE_CREDENTIAL_FALLBACK_ATTRS:
        mod = sys.modules.get(mod_path)
        if mod is not None and hasattr(mod, attr):
            monkeypatch.setattr(mod, attr, _NONEXISTENT_CONFIG, raising=False)


# Operational feature flags that the production / dispatch-worker environment
# exports (a systemd unit env, the dispatch worker's shell) but that unit tests
# must not inherit. Unlike the external credentials above, these don't gate
# network dispatch — they switch code down a *different behavioral branch*. The
# canonical case: SIBYL_PAPER_LEDGER_CANONICAL=1 (ADR-013 phase-5 cutover) makes
# create_live_trader fold the live `paper_ledger_events` Postgres table over the
# boot checkpoint; when it leaks into the test env, the checkpoint-restore unit
# tests (TestPaperPositionRestore) read real local paper-trading rows and fail —
# deterministic on a box running the paper-trading flywheel, green in CI (which
# never sets it). Tests that exercise the ON path call reconcile_on_boot directly
# with an explicit db=, so forcing the flag OFF here is safe: no unit test reads
# the var by name.
_OPERATIONAL_FLAG_ENV_VARS = frozenset(
    {
        "SIBYL_PAPER_LEDGER_CANONICAL",
        # SIBYL_PAPER_LEDGER_SHADOW=1 is set in /etc/sibyl/env on the production
        # host. It is the ONLY gate on the shadow-ledger producers, so inheriting
        # it lets a test's mock values become real `paper_ledger_events` rows —
        # which happened: a fabricated GOOG row carrying a test mock's
        # `close-goog` order id reached production and was later mistaken for an
        # accounting discrepancy.
        "SIBYL_PAPER_LEDGER_SHADOW",
    }
)


@pytest.fixture(autouse=True)
def _neutralize_operational_flags(request, monkeypatch):
    """Make tests hermetic w.r.t. ambient operational feature flags.

    Autouse + setup-time, mirroring ``_scrub_external_credentials``: a test that
    wants a flag ON sets it via its own ``monkeypatch.setenv`` (which runs after
    this fixture and wins).

    Unlike ``_scrub_external_credentials``, this runs for ``@pytest.mark.integration``
    too. That exemption is right for credentials — an integration test legitimately
    needs real ones — but exactly wrong for these flags. Integration tests are the
    ones that reach a real database, so exempting them meant the only tests that
    *could* write to production were also the only ones not protected from the
    flag that authorizes the write.
    """
    for var in _OPERATIONAL_FLAG_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def pytest_collection_modifyitems(config, items):
    """Give XGBoost-fitting (`@pytest.mark.slow`) tests headroom over the global
    30s timeout.

    The global ``timeout = 30`` (pyproject.toml) is a hang-guard — it catches a
    hung CLI/SDK call masquerading as a flake. But ``slow``-marked tests
    legitimately *fit models*; under self-hosted-runner CPU contention
    (pytest-xdist workers + many concurrent CI jobs competing for cores) even
    SIBYL_TEST_MODE's reduced params can blow past 30s of wall-clock — not
    compute — and red the ``test (domains)`` shard with spurious Timeout
    failures (a different trainer test each run). Granting only the slow tests
    180s removes the contention race while keeping the 30s hang-guard in force
    for every other test; 180s is still far short of a true hang.

    A pre-existing explicit ``@pytest.mark.timeout(...)`` on a test always wins.
    """
    for item in items:
        if item.get_closest_marker("slow") and not item.get_closest_marker("timeout"):
            item.add_marker(pytest.mark.timeout(180))
