"""Sibyl configuration module.

Configuration loading follows three patterns:

1. **SibylConfig via load_config()** — Main trading configuration.  Merges
   system, user, project, and env-override TOML files into a single typed
   ``SibylConfig`` dataclass (see ``loader.py`` and ``schema.py``).

2. **configs/supervisor.toml** — Loaded directly by the supervisor service
   (``sibyl.supervisor``).  The supervisor runs as a separate systemd unit
   with its own lifecycle (restart policy, watchdog) and needs independent
   config without pulling in the full trading schema.

3. **configs/research_sources.toml** — Loaded directly by the research scout
   (``sibyl.research.scout``).  This is a read-only catalog of external
   sources (arXiv, Reddit, GitHub, etc.) unrelated to the trading config
   schema, so it stays outside ``SibylConfig``.
"""
