"""Try-restart the serving daemon after a promotion flip (P0-4b).

The problem this closes
-----------------------
Registry promotions are metadata flips. The paper daemons resolve
``model_dir="@production"`` / ``"@paper_active"`` **once at startup**
(``cli/factory.py::_resolve_model_dir``) and never re-query, so a gate-passing
promotion reaches the live serving path only when something happens to restart
that daemon — a deploy, a crash, an unrelated bounce. ``factory.py`` documents
this as "propagation on the next service start", i.e. a restart lottery: the
flywheel's actuation claim was really "whenever the box next reboots".

This module makes propagation *scheduled* instead: a promotion asks systemd to
restart the domain's serving unit.

Deliberate choices
------------------
``try-restart``, never ``restart``. ``try-restart`` is a no-op on a unit that
is not currently running, so a promotion can never START a daemon an operator
deliberately stopped (that silence is the paper-daemon watchdog's business, not
the promotion's). It only bounces what is already serving.

BOTH systemd scopes are attempted. The repo ships some paper units system-scope
(mlb) and others user-scope (nhl/nfl), with crypto in both — the same scope
drift the 2026-07-30 watchdog fix had to absorb. Trying both is simpler and
safer than encoding a per-unit scope map that silently rots.

Fail-soft, always. A restart failure must never wedge or reverse a promotion:
the registry flip already happened and is the durable decision. Every failure
is logged and reported in the outcome, never raised.

Refuses to act under pytest (see ``_host_mutation_refused_under_test``) — this
executes ``systemctl`` against the developer's own machine.
"""

from __future__ import annotations

import logging
import os
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Domain -> the unit(s) whose in-process model resolution a promotion invalidates.
# Only PAPER serving units: the live crypto book is hardcode-pinned to a
# model_dir (never a registry sentinel), so no live-capital path is touched here.
SERVING_UNITS: dict[str, tuple[str, ...]] = {
    "mlb": ("sibyl-paper-mlb.service",),
    "nhl": ("sibyl-paper-nhl.service",),
    "nfl": ("sibyl-paper-nfl.service",),
    "crypto": ("sibyl-paper-crypto.service",),
    "economics": ("sibyl-paper-economics.service",),
    "weather": ("sibyl-paper-weather.service",),
    # equities serving is operator-pinned by recorded decision (ADR-026
    # re-deferrals) — a promotion must NOT bounce it.
}

_ENV_FLAG = "SIBYL_PROMOTION_RESTART"
_TIMEOUT_S = 30


def _host_mutation_refused_under_test(runner: Callable[..., object] | None) -> bool:
    """True when a real ``systemctl`` call must be refused (pytest in-process).

    REFUSE-AND-RECORD, not raise — deliberately different from
    ``paper_ledger.AmbientDbWriteUnderTest`` (#1568), and the difference is the
    blast radius. A stray DB write is permanent, invisible, and always a bug,
    so it must abort loudly. A restart here is an INCIDENTAL side effect of the
    function under test: promotion-gate tests legitimately call
    ``auto_promote_domain(dry_run=False)`` against a fake registry and have no
    business knowing this module exists. Raising would force every such test to
    care; skipping protects the developer's machine just as completely, and the
    refusal is reported in ``RestartOutcome.skipped_reason`` (plus a log line)
    so it is never silent.

    Both conditions are load-bearing, mirroring the paper-ledger guard: a stray
    exported ``PYTEST_CURRENT_TEST`` must not disable restarts inside the live
    promotion path, and a production daemon never imports pytest — so requiring
    the module too makes an env-var leak inert, and keeps the guard out of
    subprocesses, which inherit the variable but not the interpreter state.
    Tests that want the behavior inject ``runner=`` and are unaffected.
    """
    return bool(
        runner is None and os.environ.get("PYTEST_CURRENT_TEST") and "pytest" in sys.modules
    )


@dataclass
class RestartOutcome:
    """Command receipts, not evidence that a process restarted or loaded a model.

    ``restarted`` remains empty for compatibility: try-restart returning zero
    also means a stopped unit accepted a no-op. No runtime identity probe is
    available here to establish restart completion or serving confirmation.
    """

    domain: str
    attempted: tuple[str, ...] = ()
    restarted: list[str] = field(default_factory=list)
    accepted_requests: list[str] = field(default_factory=list)
    skipped_reason: str | None = None
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "domain": self.domain,
            "attempted": list(self.attempted),
            "restarted": self.restarted,
            "accepted_requests": self.accepted_requests,
            "serving_confirmed": False,
            "skipped_reason": self.skipped_reason,
            "errors": self.errors,
        }


def try_restart_serving(
    domain: str,
    *,
    dry_run: bool = False,
    runner: Callable[..., subprocess.CompletedProcess] | None = None,
) -> RestartOutcome:
    """Ask systemd to bounce ``domain``'s serving unit(s). Never raises.

    Returns a :class:`RestartOutcome` describing what happened, so the caller
    can log it honestly rather than assuming success.
    """
    out = RestartOutcome(domain=domain)

    if os.environ.get(_ENV_FLAG, "1").strip().lower() in ("0", "false", "no", "off"):
        out.skipped_reason = f"{_ENV_FLAG} disabled"
        return out
    if dry_run:
        out.skipped_reason = "dry_run"
        return out

    units = SERVING_UNITS.get(domain, ())
    if not units:
        # Not an error: equities is deliberately absent (operator-pinned).
        out.skipped_reason = f"no serving unit mapped for domain {domain!r}"
        return out
    out.attempted = units

    if _host_mutation_refused_under_test(runner):
        out.skipped_reason = "refused under pytest (no runner injected)"
        logger.info("promotion restart: %s", out.skipped_reason)
        return out
    run = runner or subprocess.run

    for unit in units:
        # BOTH scopes, ALWAYS — no short-circuit on the first success.
        #
        # An earlier revision `break`-ed after the user-scope leg succeeded,
        # which contradicted this module's own claim to attempt both scopes and
        # created a SPLIT BRAIN: a unit running in user AND system scope (the
        # repo ships exactly that drift — see the module docstring) would keep
        # a stale system-scope daemon serving the OLD model while the user-scope
        # one picked up the new one. Two daemons, two models, one domain, and
        # the promotion log would claim success. `try-restart` is a no-op on a
        # unit that is not running, so attempting the second scope costs one
        # cheap call and can never start something that was stopped.
        accepted_any = False
        for argv in (
            ["systemctl", "--user", "try-restart", unit],
            ["sudo", "-n", "systemctl", "try-restart", unit],
        ):
            try:
                proc = run(argv, capture_output=True, text=True, timeout=_TIMEOUT_S, check=False)
            except Exception as exc:  # noqa: BLE001 — SAFETY: never wedge a promotion
                out.errors.append(f"{unit} ({argv[0]}): {exc}")
                continue
            if getattr(proc, "returncode", 1) == 0:
                out.accepted_requests.append(f"{unit} ({argv[0]})")
                accepted_any = True
                logger.info("promotion restart: request accepted for %s (%s)", unit, argv[0])
        if not accepted_any:
            # Not necessarily a problem: the unit may legitimately be stopped
            # or absent in both scopes. Visible, not alarming.
            logger.info(
                "promotion restart: no request accepted for %s",
                unit,
            )
    return out


def restart_after_promotion(domain: str, *, dry_run: bool = False) -> dict[str, object]:
    """The ONLY entry point a promotion path may call. Swallows everything.

    ``try_restart_serving`` documents "never raises", but a promotion caller
    must not have to trust that claim, because the cost of it being wrong is
    severe and silent: ``sports_promotion.auto_promote_domain`` wraps its body
    in an ``except Exception`` that is "fail-closed by contract", so an
    exception escaping the restart would make the function report the
    promotion as FAILED **after ``registry.promote()`` had already committed
    it** — a durable registry flip recorded as a failure, which is precisely
    the guard-vs-actuator asymmetry that caused the 2026-07-29 dx-paper
    incident.

    So the boundary is here, it catches ``BaseException`` (a timeout surfacing
    as ``SystemExit``, a ``KeyboardInterrupt`` landing mid-restart, or any
    future guard that raises outside the ``Exception`` hierarchy must not be
    able to reverse a completed promotion), and it also covers ``as_dict()``
    so no caller has to touch the outcome object outside this try.
    """
    try:
        return try_restart_serving(domain, dry_run=dry_run).as_dict()
    except BaseException as exc:  # noqa: BLE001 — SAFETY: a promotion is already durable
        logger.warning("promotion serving-restart failed for %s: %r", domain, exc, exc_info=True)
        return {"domain": domain, "restart_error": repr(exc), "serving_confirmed": False}
