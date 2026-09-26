"""What the weather book SERVES, as a code capability (RSI S2', 2026-09-26).

The weather paper book loads its pinned ``model_dir`` (``/etc/sibyl/paper_weather.toml``:
``models/weather_v2``). It does not load the registry's ``production`` or
``paper_active`` weather row, and it cannot serve a promoted θ of the
``weather_logit_blend`` family at all: a θ is a transform of the incumbent's ladder and
the market's mids, which only RSI S3 (production serving, "PR-7") runs at decision time.

So until S3 ships, an automatic registry write that moves a weather model into a
SERVING tier would make the registry disagree with what the book trades. The autopilot
refuses those writes while this is ``False`` (``retrain_loop._weather_serving_interlock``),
and the operator's manual ``sibyl model promote`` warns loudly. S3's PR, the one that
makes the book serve the registry's row, flips this to ``True`` and removes the refusal.
"""

from __future__ import annotations

#: True only once the weather book serves the registry's production (and paper_active)
#: weather row. Flipped by RSI S3's PR, never by configuration.
SERVES_REGISTRY_PRODUCTION: bool = False

#: The consequence a refused or overridden weather serving-tier write would have.
NOT_SERVED_CONSEQUENCE = (
    "the weather book serves its pinned model_dir (weather_v2), not the registry's "
    "serving tiers (RSI S3 not deployed): the weather book will keep trading weather_v2, "
    "and the registry will not match what is served"
)
