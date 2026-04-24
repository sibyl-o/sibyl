"""Bybit exchange integration — perpetual futures for funding-rate arbitrage.

Part of Sibyl Track A (hail-mary alpha pivot, 2026-04-24). Used for the
SHORT-perp leg of a delta-neutral long-spot-short-perp funding harvest
strategy (spot side runs on Kraken).

Only the perp (USDT linear) API surface is implemented. Spot, inverse,
and options endpoints are out of scope — use Kraken for spot and the
existing OCaml DX stack for options.
"""

from sibyl.exchanges.bybit.auth import BybitAuth
from sibyl.exchanges.bybit.client import BybitClient

__all__ = ["BybitAuth", "BybitClient"]
