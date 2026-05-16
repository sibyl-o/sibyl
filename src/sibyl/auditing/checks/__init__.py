"""Importing this package side-effects-registers all MVA checks.

The module-level imports below trigger the ``@register_check`` decorators
in each submodule, populating the framework's registry. ``AuditRunner.run()``
then iterates over what's registered.
"""

from sibyl.auditing.checks import (  # noqa: F401
    config,
    dashboard,
    data,
    festina,
    flywheel,
    models,
    runtime,
    scripts,
    systemd,
)

__all__ = [
    "config",
    "dashboard",
    "data",
    "festina",
    "flywheel",
    "models",
    "runtime",
    "scripts",
    "systemd",
]
