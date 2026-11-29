"""Which registry tiers the weather book SERVES, as a code capability (RSI S2', RSI S3).

The weather paper book loads its pinned ``model_dir`` (``/etc/sibyl/paper_weather.toml``:
``models/weather_v2``). Since RSI S3 it also SERVES the registry's ``paper_active`` weather
row when that row is a θ of the ``weather_logit_blend`` family: a θ is a transform of the
incumbent's ladder and the market's mids, run at decision time by
:mod:`sibyl.domains.weather.theta_serving` (the book opts in with
``[domains.weather] serve_registry_theta = true``). It never serves the registry's
``production`` row: the book stays pinned to the parent, so a production write would make
the registry name a model the book does not trade.

So the capability is PER TIER, not a bool (RSI S3 decision 1). An automatic registry
write that moves a weather model into a tier outside :data:`SERVED_TIERS` would make the
registry disagree with what the book trades, and the autopilot refuses it
(``retrain_loop._weather_serving_interlock``); the operator's manual
``sibyl model promote`` into such a tier proceeds and warns loudly. An automatic write
INTO a served tier (the canary's Edge A) takes the family's registration lock
(``registry.transition(lock_keys=...)``). Flipped by code review, never by configuration.
"""

from __future__ import annotations

#: The registry tiers the weather book serves. Read as EXACTLY a frozenset of tier names:
#: anything else, or a fault reading it, serves nothing (fail closed). RSI S3 serves
#: ``paper_active`` only; ``production`` stays refused (graduation is operator-only).
SERVED_TIERS: frozenset[str] = frozenset({"paper_active"})

#: The consequence a refused or overridden weather write into an UNSERVED tier would have.
NOT_SERVED_CONSEQUENCE = (
    "the weather book serves its pinned model_dir (weather_v2) and the registry's "
    "paper_active θ, never the registry's production row: the weather book will keep "
    "trading weather_v2, and the registry will not match what is served"
)
