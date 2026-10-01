"""One retrain-freeze policy for WEATHER, read by every door that trains it (monday audit
S5; R1 W1/W2; R2).

A freeze is a config fact in ``configs/autopilot.toml``: ``[domains.weather]``
``retrain_frozen_until`` (a TOML date) and ``retrain_frozen_reason`` (non-blank), both or
neither. Before the date the domain is ``frozen``; on or after it, ``freeze_expired``.
BOTH HOLD: the calendar never resumes training (look-1 can slip past any date), only
removing both keys, after approval, does.

ONLY a domain with a guarded training boundary may be frozen, today weather (the keys of
``SERVING_BOOK_CONFIGS``). The loader REFUSES the pair under any other domain (R2): mlb,
nhl, nfl, crypto, equities and economics train through doors that never read it (the
sports weekly retrains, the on-completion and on-freshness scripts, the nfl train unit),
so a freeze there would be silently partial.

The weather doors, from a grep of every trainer invocation (2026-10-01):

* :func:`sibyl.autopilot.retrain_loop.run_once` (``sibyl autopilot retrain``: the weekly
  ``--all`` unit, and the drift-ticket consumer's dispatch) records the decision and
  never trains or backtests. A ``--config`` override is frozen if EITHER it or the
  canonical config says so (R2).
* :mod:`sibyl.research.retrain_consumer` consults :func:`current_freeze` before it
  dispatches, and closes the ticket as ``frozen`` / ``freeze_expired``.
* :class:`sibyl.supervisor.retrainer.SupervisorRetrainer` consults it before it
  dispatches: that path trains into ``models/<d>_staged`` and then PROMOTES.
* ``sibyl train weather`` (``cli.training._train_weather``, the weather TRAINING
  BOUNDARY the doors above reach) calls :func:`guard_training_output`: while frozen it
  refuses to write a model_dir a serving book loads. A research train elsewhere is
  allowed.
* ``sibyl train bayesian`` (``cli.training._train_bayesian``, R2): the same guard, and
  while frozen it refuses the domain's DEFAULT Bayesian train (which auto-registers);
  only an explicit research ``--output`` may run.

The config is resolved from the repo root, never the cwd. A config that cannot be
loaded refuses training: fail closed, loudly.
"""

from __future__ import annotations

import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from sibyl.civil import Basis, civil_day

#: src/sibyl/autopilot/retrain_freeze.py -> the repo root.
REPO_ROOT = Path(__file__).resolve().parents[3]
AUTOPILOT_CONFIG = REPO_ROOT / "configs" / "autopilot.toml"
FREEZE_KEYS = ("retrain_frozen_until", "retrain_frozen_reason")
#: The paper-book configs that SERVE a domain's model from a pinned ``model_dir``: the
#: repo's copy and the deployed one the unit actually runs (``ExecStart --config
#: /etc/sibyl/...``). A repo copy must be readable; a deployed copy is read where it exists.
SERVING_BOOK_CONFIGS: dict[str, tuple[tuple[Path, bool], ...]] = {
    "weather": (
        (REPO_ROOT / "configs" / "paper_weather.toml", True),
        (REPO_ROOT / "configs" / "paper_weather_ensemble.toml", True),
        (Path("/etc/sibyl/paper_weather.toml"), False),
        (Path("/etc/sibyl/paper_weather_ensemble.toml"), False),
    ),
}


class FreezeConfigUnavailable(RuntimeError):
    """The config the freeze lives in could not be loaded: nothing may train."""


class TrainingRefused(RuntimeError):
    """A train the freeze forbids (or cannot rule on)."""


@dataclass(frozen=True)
class RetrainFreeze:
    domain: str
    until: date
    reason: str
    expired: bool

    @property
    def decision(self) -> str:
        return "freeze_expired" if self.expired else "frozen"

    @property
    def message(self) -> str:
        head = (
            f"retrain freeze EXPIRED on {self.until.isoformat()} (UTC) and still holding"
            if self.expired
            else f"retrain frozen until {self.until.isoformat()} (UTC)"
        )
        return (
            f"{head}: {self.reason}. To resume, remove BOTH retrain_frozen_until and "
            f"retrain_frozen_reason from [domains.{self.domain}] in configs/autopilot.toml, "
            "after approval"
        )


def parse_retrain_freeze(section: Mapping[str, Any], *, where: str) -> tuple[date | None, str]:
    """The freeze pair of one ``[domains.<d>]`` section: both keys or neither.

    PRESENCE decides, not truthiness (R1 W5): a present but blank reason, or either key
    alone, is refused at load, so a half-written freeze never reads as no freeze. tomllib
    returns a date-time as ``datetime``, a ``date`` subclass, so it is refused first.
    """
    present = [k for k in FREEZE_KEYS if k in section]
    if not present:
        return None, ""
    if len(present) == 1:
        raise ValueError(f"{where}: {present[0]} without its pair; set both {FREEZE_KEYS}")
    raw_until, raw_reason = section["retrain_frozen_until"], section["retrain_frozen_reason"]
    if isinstance(raw_until, datetime) or not isinstance(raw_until, date):
        raise ValueError(
            f"{where}: retrain_frozen_until must be a TOML date literal such as 2026-11-30 "
            f"(got {raw_until!r})"
        )
    if not isinstance(raw_reason, str) or not raw_reason.strip():
        raise ValueError(f"{where}: retrain_frozen_reason must be a non-blank string")
    return raw_until, raw_reason.strip()


def freeze_from(
    domain: str, until: date | None, reason: str, now: datetime
) -> RetrainFreeze | None:
    """The freeze ``until`` / ``reason`` impose at ``now``. The date is an operator's
    config date with no venue behind it: a UTC day, declared."""
    if until is None:
        return None
    return RetrainFreeze(
        domain=domain,
        until=until,
        reason=reason,
        expired=civil_day(now, Basis.INTERNAL_UTC) >= until,
    )


def resolve_config_path(path: str | Path | None) -> Path:
    """A relative config path resolves from the repo root, never the cwd (R1 W2)."""
    p = Path(path) if path is not None else AUTOPILOT_CONFIG
    return p if p.is_absolute() else REPO_ROOT / p


def current_freeze(
    domain: str, *, now: datetime | None = None, config_path: str | Path | None = None
) -> RetrainFreeze | None:
    """The domain's freeze per the autopilot config, loaded and validated in full.

    Raises :class:`FreezeConfigUnavailable` when it cannot be loaded (missing,
    unparseable, an unknown key): the caller must not train.
    """
    from sibyl.autopilot.retrain_loop import AutopilotConfig

    path = resolve_config_path(config_path if config_path is not None else AUTOPILOT_CONFIG)
    try:
        cfg = AutopilotConfig.load(path, required=True)
    except (OSError, ValueError, TypeError, tomllib.TOMLDecodeError) as exc:
        # TypeError (R2 pin): a mistyped value (`min_shadow_weeks = [1]`) raises it from
        # int()/float(), and it must not escape as a traceback past the door.
        raise FreezeConfigUnavailable(
            f"the retrain-freeze config {path} cannot be loaded ({type(exc).__name__}: {exc})"
        ) from exc
    d = cfg.for_domain(domain)
    return freeze_from(
        domain, d.retrain_frozen_until, d.retrain_frozen_reason, now or datetime.now(UTC)
    )


def serving_model_dirs(domain: str) -> list[Path]:
    """Every ``model_dir`` a serving book of ``domain`` loads, resolved from the repo root
    (the books run there). Read from the books' own configs, never a name kept here."""
    dirs: list[Path] = []
    for cfg_path, required in SERVING_BOOK_CONFIGS.get(domain, ()):
        try:
            # stat(), not exists(): only FileNotFoundError means "absent". exists() may
            # swallow other errors on some Pythons, which would skip a deployed book.
            cfg_path.stat()
            exists = True
        except FileNotFoundError:
            exists = False
        except OSError as exc:
            # An untraversable /etc/sibyl raises PermissionError from exists() (R2 pin):
            # whether the deployed book exists cannot be told, so nothing may be ruled on.
            raise TrainingRefused(
                f"cannot tell whether the serving book config {cfg_path} exists: {exc}"
            ) from exc
        if not exists:
            if required:
                raise TrainingRefused(f"the serving book config {cfg_path} is missing")
            continue
        try:
            raw = tomllib.loads(cfg_path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise TrainingRefused(
                f"the serving book config {cfg_path} is unreadable: {exc}"
            ) from exc
        domains = raw.get("domains")
        section = domains.get(domain) if isinstance(domains, dict) else None
        model_dir = section.get("model_dir") if isinstance(section, dict) else None
        if not isinstance(model_dir, str) or not model_dir:
            raise TrainingRefused(f"{cfg_path} names no [domains.{domain}] model_dir")
        p = Path(model_dir)
        dirs.append((p if p.is_absolute() else REPO_ROOT / p).resolve())
    return dirs


def guard_training_output(
    domain: str,
    output_dir: str | Path,
    *,
    now: datetime | None = None,
    config_path: str | Path | None = None,
) -> RetrainFreeze | None:
    """The TRAINING BOUNDARY (R1 W1): raise :class:`TrainingRefused` when the freeze
    config cannot be loaded, or when ``domain`` is frozen (or expired) and ``output_dir``
    is, or is inside, a model_dir a serving book loads. Returns the freeze, or ``None``,
    when the train may proceed (a research train to another directory)."""
    try:
        freeze = current_freeze(domain, now=now, config_path=config_path)
    except FreezeConfigUnavailable as exc:
        raise TrainingRefused(f"refusing to train {domain}: {exc}") from exc
    if freeze is None:
        return None
    out = Path(output_dir).resolve()
    for served in serving_model_dirs(domain):
        if out == served or served in out.parents:
            raise TrainingRefused(
                f"refusing to write {out}: a serving {domain} book loads {served}, and "
                f"{freeze.message}"
            )
    return freeze
