"""Static ticker-prefix → domain fallback for orphaned settlements.

Background
----------
``LiveTrader._settle_expired`` writes a ``SettlementEvent`` for every
contract that the per-domain settler resolves. Each event carries a
``domain`` string that the flywheel (``AnomalyToTicketSubscriber``,
per-domain calibration trackers, the cross-domain digest) uses to
route the event correctly. The domain is sourced in priority order:

  1. ``sig_data['domain']`` from the in-memory ``_signal_registry`` —
     populated when the original trade signal was generated.
  2. ``self._domain_registry.get_plugin(contract_id).name`` — works for
     any contract whose parser is registered.
  3. **This module: static ticker-prefix → domain lookup** — runs only
     when both above fail. Independent of process state so a misconfigured
     registry can't silently strand events with ``domain=''``.

The 2026-05-09 ingest-hardening session added (2). This module adds (3)
as a defense-in-depth layer, after a 44-event orphan flood was observed
in ``sibyl_events`` (mostly ``KXFEDDECISION-*`` Fed-decision tickers
settled with empty-string domain). Whether the orphans predated the (2)
fix or actually slipped through it, having a third independent path
guards the flywheel against a class of regression that is otherwise
invisible (the orphans surface only via cross-domain ad-hoc SQL).

Scope
-----
Intentionally a thin static map. Authoritative ticker→domain resolution
lives in ``ContractParser.can_handle`` per-domain; this module exists
ONLY as a final fallback when the parser path has failed. It encodes
the prefix conventions that have shipped in production tickers as of
2026-05-10. Adding a new prefix is a 2-line patch; no tests need
migrating because the per-domain parser is still the source of truth.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Final

if TYPE_CHECKING:
    from sibyl.markets.futures_registry import FuturesContractRegistry

# Prefix → domain map. Order: longest prefix wins on tie (so KXFEDDECISION
# beats KXFED if both were ever present). The current set has no
# collisions; the sort-by-length is preserved for forward compatibility.
_PREFIX_DOMAIN: Final[dict[str, str]] = {
    # Economics — multiple Kalshi ticker families, all economics.
    "KXFEDDECISION": "economics",
    "KXFEDCOMBO": "economics",
    "KXRATECUTCOUNT": "economics",
    "KXPAYROLLS": "economics",
    "KXUNEMPLOYMENT": "economics",
    "KXLCPIMAXYOY": "economics",
    "KXRETAIL": "economics",
    "KXCPI": "economics",
    "KXGDP": "economics",
    "KXPCE": "economics",
    "KXRATE": "economics",  # generic Fed-rate prefix
    # Crypto — Kalshi spot threshold contracts. The crypto parser owns
    # the canonical mapping; these are belt-and-suspenders.
    "KXBTC": "crypto",
    "KXETH": "crypto",
    "KXSOL": "crypto",
    "KXAVAX": "crypto",
    # Sports — Kalshi binary game tickers.
    "KXNFL": "nfl",
    "KXNFLGAME": "nfl",
    "KXMLB": "mlb",
    "KXMLBGAME": "mlb",
    "KXNHL": "nhl",
    "KXNHLGAME": "nhl",
    "KXNBA": "nba",  # not currently a Sibyl domain; reserved
    # Weather — temperature/snow/rain/wind, both legacy and compact form.
    # KXHIGH and KXLOW MUST be ordered AFTER any longer-matching variant
    # if added (none today); current dict iteration uses the sorted-by-
    # length view from ``_resolve_by_longest_prefix``.
    "KXHIGH": "weather",
    "KXLOW": "weather",
    "KXSNOW": "weather",
    "KXRAIN": "weather",
    "KXWIND": "weather",
}

# Pre-sorted longest-first so ``startswith`` resolves the most-specific
# prefix when overlapping prefixes exist (e.g. KXFEDDECISION before
# KXFED). Cached at import time; the dict is frozen via Final.
_PREFIXES_LONGEST_FIRST: Final[tuple[tuple[str, str], ...]] = tuple(
    sorted(_PREFIX_DOMAIN.items(), key=lambda kv: -len(kv[0]))
)


def _futures_root_is_known(contract_id: str) -> bool:
    """True when ``contract_id`` is a futures contract (``{ROOT}{month}{yy}``).

    Futures symbols are bare CME-style roots (``MESM26`` → root ``MES``), not a
    Kalshi prefix, so they can't live in ``_PREFIX_DOMAIN`` without ambiguity
    (a 2-char ``ES`` prefix would false-match unrelated tickers). Validate the
    stripped root against the canonical ``FuturesContractRegistry`` instead.
    Fail-soft: any import/parse error returns False so the caller falls through
    to the prefix scan. The registry is cached on the module to avoid re-reading
    ``configs/futures_specs.json`` on every resolve.
    """
    # Month code (1 char) + 2-digit year → strip the trailing 3 chars.
    if len(contract_id) < 4:
        return False
    root = contract_id[:-3]
    try:
        return _futures_registry().has_family(root)
    except Exception:
        return False


_FUTURES_REGISTRY: FuturesContractRegistry | None = None


def _futures_registry() -> FuturesContractRegistry:
    """Lazily construct + cache the futures registry (reads JSON once)."""
    global _FUTURES_REGISTRY
    if _FUTURES_REGISTRY is None:
        from sibyl.markets.futures_registry import FuturesContractRegistry

        _FUTURES_REGISTRY = FuturesContractRegistry()
    return _FUTURES_REGISTRY


def resolve_domain_from_ticker(contract_id: str) -> str | None:
    """Return the domain name for ``contract_id`` based on known prefixes.

    Returns ``None`` for unknown prefixes — callers should treat that as
    "fall back to whatever upstream provided, including empty string."
    Strips a leading ``FX-`` ForecastEx prefix before lookup so IBKR-
    routed weather contracts resolve correctly.

    Examples
    --------
    >>> resolve_domain_from_ticker("KXFEDDECISION-26APR-H26")
    'economics'
    >>> resolve_domain_from_ticker("KXHIGHNY-26MAY10-T79")
    'weather'
    >>> resolve_domain_from_ticker("FX-KXHIGH-26MAY10-NY-T79")
    'weather'
    >>> resolve_domain_from_ticker("UNKNOWN-12345")
    """
    if not contract_id:
        return None
    cid_upper = contract_id.upper()
    # Strip the ForecastEx prefix; weather contracts route via FX- on IBKR.
    if cid_upper.startswith("FX-"):
        cid_upper = cid_upper[3:]
    # Futures roots (MESM26 → MES) are bare symbols, not Kalshi prefixes —
    # resolve them against the canonical registry before the prefix scan.
    if _futures_root_is_known(cid_upper):
        return "futures"
    for prefix, domain in _PREFIXES_LONGEST_FIRST:
        if cid_upper.startswith(prefix):
            return domain
    return None


def known_prefixes() -> tuple[str, ...]:
    """Read-only view of the prefix set — useful for tests and audits."""
    return tuple(_PREFIX_DOMAIN.keys())
