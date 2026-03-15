"""Autonomous supervisor for Sibyl paper trading.

Three-timer architecture:
  - Watcher (5 min): scan paper states, replay settlements, queue refits
  - Retrainer (on-demand): subprocess train → validate → deploy
  - Analyst (daily): Claude Haiku diagnosis + meta-learning
"""

from sibyl.supervisor.config import SupervisorConfig
from sibyl.supervisor.state import SupervisorState, locked_state

__all__ = ["SupervisorConfig", "SupervisorState", "locked_state"]
