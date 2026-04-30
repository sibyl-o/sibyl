"""Importing this package side-effects-registers all MVA checks.

The module-level imports below trigger the ``@register_check`` decorators
in each submodule, populating the framework's registry. ``AuditRunner.run()``
then iterates over what's registered.
"""

from sibyl.auditing.checks import config, runtime, scripts  # noqa: F401

__all__ = ["config", "runtime", "scripts"]
