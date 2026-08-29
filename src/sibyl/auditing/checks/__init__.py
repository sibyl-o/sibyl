"""Importing this package side-effects-registers all MVA checks.

The module-level imports below trigger the ``@register_check`` decorators
in each submodule, populating the framework's registry. ``AuditRunner.run()``
then iterates over what's registered.
"""

from sibyl.auditing.checks import (  # noqa: F401
    anomaly,
    chat_ops,
    config,
    dashboard,
    data,
    domains,
    exit_contract,
    festina,
    flywheel,
    models,
    outbox_tripwires,
    r_deps,
    routines,
    runtime,
    scripts,
    systemd,
    verdict_collector,
)

__all__ = [
    "anomaly",
    "chat_ops",
    "config",
    "dashboard",
    "data",
    "domains",
    "exit_contract",
    "festina",
    "flywheel",
    "models",
    "outbox_tripwires",
    "r_deps",
    "routines",
    "runtime",
    "scripts",
    "systemd",
    "verdict_collector",
]
