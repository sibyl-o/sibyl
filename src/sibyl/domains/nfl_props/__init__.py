"""NFL player-prop OBSERVER domain (Phase 0 — record-only; never routed).

Design: docs/superpowers/specs/2026-08-29-nfl-player-props-design.md.
Kalshi lists props as ladders of independent binary ``greater`` rungs
(``KXNFLPASSYDS-26SEP10SFLAR-SFBPURDY13-350``, floor_strike 349.5). This
package parses them, resolves players to gsis_id, and scores baselines
against the decision-time market ladder. It is deliberately NOT registered
as a trading domain in Phase 0.
"""
