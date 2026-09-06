"""src/sibyl/trading/basis/brr.py — BRR reference-rate fetcher (fail-closed).

The CF Benchmarks Bitcoin Reference Rate (BRR) is published once daily at
4 pm London time and is the official settlement index for CME bitcoin futures.
We read it from the ``__NEXT_DATA__`` block embedded in the public
cfbenchmarks.com page — no API key required.

.. warning::

    ``validate_brr()`` MUST be called before any use of a fetched BRR.
    The ``__NEXT_DATA__`` block can contain stale pre-rendered values — in
    Phase-0 testing we observed ~108,214.20 vs ~61,910.00 live spot (~75%
    deviation). A stale or insane BRR blocks entries; it never falls back to
    spot price (fail-closed per global constraints §3).

Key path discovered from live capture (2026-07-03):
    ``props → pageProps → indexConfig → rrs``
    Each entry: ``{"value": "<float_str>", "time": <int_ms>, "star": null}``
    The entry with the largest ``time`` (milliseconds since Unix epoch) is the
    most recent BRR publication.

RTI variant discovered from live capture (2026-08-10, the 2026-08-06 basis
breakage): RTI-type pages (e.g. ``ETHUSD_RTI``) carry no ``rrs`` key at all —
the series lives at ``props → pageProps → indexConfig → rtis`` with the same
``{"value": "<float_str>", "time": <int_ms>}`` entries (no ``star``). The
parser selects the series key from the page's own ``pageProps.indexType``
declaration ("RR" → ``rrs``, "RTI" → ``rtis``; both observed live
2026-08-10), fails closed on an unrecognized declared type, and only probes
``rrs`` then ``rtis`` when the page declares nothing. An empty or wrong-typed
selected series is always an error — never a silent substitution of the other
series.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime

from sibyl.trading.basis.margin import _round_half_away

_NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
    re.DOTALL,
)

CFB_BASE = "https://www.cfbenchmarks.com"
_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
_TIMEOUT_S = 15.0


@dataclass(frozen=True)
class BRRValue:
    """A validated BRR point-in-time observation.

    Parameters
    ----------
    value_cents:
        BRR price in integer cents (BRR_USD × 100, rounded half-up).
    as_of:
        Publication timestamp (UTC-aware).
    """

    value_cents: int
    as_of: datetime


def parse_brr_next_data(html: str, index_id: str) -> BRRValue:
    """Extract the most recent reference rate from a cfbenchmarks.com HTML page.

    Parses the embedded ``__NEXT_DATA__`` JSON block and returns the entry
    with the largest ``time`` in ``props.pageProps.indexConfig.rrs`` (RR-type
    pages, e.g. BRR) or ``…indexConfig.rtis`` (RTI-type pages, e.g.
    ETHUSD_RTI, which carry no ``rrs`` key — observed live 2026-08-10).

    Parameters
    ----------
    html:
        Full HTML body of the cfbenchmarks index page.
    index_id:
        Expected CF Benchmarks identifier (e.g. ``"BRR"``). Validated against
        ``pageProps.externalIndexId`` when present.

    Raises
    ------
    ValueError
        If the ``__NEXT_DATA__`` block is absent, malformed, or belongs to a
        different index.
    """
    m = _NEXT_DATA_RE.search(html)
    if not m:
        raise ValueError("__NEXT_DATA__ not found in HTML — cfbenchmarks page structure changed")

    try:
        data = json.loads(m.group(1))
    except json.JSONDecodeError as exc:
        raise ValueError(f"__NEXT_DATA__ is not valid JSON: {exc}") from exc

    try:
        page_props = data["props"]["pageProps"]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"Unexpected __NEXT_DATA__ structure: {exc}") from exc

    # Validate the page is for the requested index when the field is present.
    page_index_id = page_props.get("externalIndexId", "")
    if page_index_id and page_index_id != index_id:
        raise ValueError(
            f"externalIndexId mismatch: page has {page_index_id!r}, requested {index_id!r}"
        )

    index_config = page_props.get("indexConfig")
    if not isinstance(index_config, dict):
        raise ValueError("indexConfig not found in __NEXT_DATA__")

    # Series-key selection (panel review of #1780): the page DECLARES its
    # series family — pageProps.indexType "RR" → ``rrs``, "RTI" → ``rtis``
    # (both verified live 2026-08-10). Honor the declaration when present; an
    # unrecognized declared type fails closed rather than shape-guessing. Only
    # an UNDECLARED page (trimmed/legacy captures) falls back to key-probing,
    # rrs first — and there a present-but-wrong-type preferred key is an
    # ERROR, never a silent fallthrough. A present-but-EMPTY series also fails
    # rather than substituting the other key: swapping a daily print for a
    # real-time tick (or vice versa) is a different economic quantity.
    series_key_by_type = {"RR": "rrs", "RTI": "rtis"}
    declared = page_props.get("indexType")
    series: list[dict] | None = None
    selected_key = ""
    if declared is not None:
        selected_key = series_key_by_type.get(declared, "")
        if not selected_key:
            raise ValueError(f"unrecognized indexType {declared!r} — refusing to guess series key")
        candidate = index_config.get(selected_key)
        if not isinstance(candidate, list):
            raise ValueError(
                f"indexConfig.{selected_key} missing or not a list "
                f"(indexType={declared!r}) — cfbenchmarks page structure changed"
            )
        series = candidate
    else:
        for key in ("rrs", "rtis"):
            if key not in index_config:
                continue
            candidate = index_config[key]
            if not isinstance(candidate, list):
                raise ValueError(
                    f"indexConfig.{key} is {type(candidate).__name__}, expected list "
                    "— cfbenchmarks page structure changed"
                )
            series, selected_key = candidate, key
            break
        if series is None:
            raise ValueError(
                "indexConfig.rrs/rtis not found in __NEXT_DATA__ — "
                "cfbenchmarks page structure changed"
            )
    if not series:
        raise ValueError(
            f"indexConfig.{selected_key} is empty — no reference-rate values available"
        )

    newest = max(series, key=lambda v: int(v["time"]))  # time is int milliseconds
    # RHAFZ (half-away-from-zero) per the house money convention — never banker's
    # round(); the BRRValue docstring documents half-up and BRR values are positive.
    value_cents = _round_half_away(float(newest["value"]) * 100)
    # as_of is the PRINT's own timestamp, parsed from the payload's "time"
    # field — never receipt time. This is load-bearing for the orchestrator's
    # contemporaneous print-time comparison (#1939): a receipt-time as_of
    # would silently reinstate the drift-since-print measurement the fix
    # abolishes.
    as_of = datetime.fromtimestamp(int(newest["time"]) / 1000, tz=UTC)
    return BRRValue(value_cents=value_cents, as_of=as_of)


async def fetch_brr(
    index_id: str = "BRR",
    http_get: Callable[[str], Awaitable[str]] | None = None,
) -> BRRValue:
    """Fetch the BRR from cfbenchmarks.com and parse it.

    Parameters
    ----------
    index_id:
        CF Benchmarks index identifier (default: ``"BRR"``).
    http_get:
        Optional injected transport: ``await http_get(url) -> html_str``.
        Tests supply canned HTML; production lazily builds an
        ``httpx.AsyncClient`` with a Mozilla User-Agent and 15 s timeout.
    """
    if http_get is None:
        import httpx  # noqa: PLC0415 — lazy; httpx is a core dep

        async def _get(url: str) -> str:
            async with httpx.AsyncClient(
                headers={"User-Agent": _UA},
                timeout=_TIMEOUT_S,
                follow_redirects=True,
            ) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                return resp.text

        http_get = _get

    url = f"{CFB_BASE}/data/indices/{index_id}"
    html = await http_get(url)
    return parse_brr_next_data(html, index_id)


def validate_brr(
    brr: BRRValue,
    *,
    spot_price_cents: int | None,
    now: datetime,
    max_age_s: float,
    sanity_band: float = 0.02,
) -> str | None:
    """Validate a BRR value before use. Returns a rejection reason or None.

    This is the fail-closed guard: a stale or insane BRR blocks entries and
    never falls back to spot price (per global constraints §3).

    Parameters
    ----------
    brr:
        The BRR observation to validate.
    spot_price_cents:
        Contemporaneous spot mid-price in cents (used for the sanity check).
        Pass ``None`` when no contemporaneous book is available — the staleness
        check still runs but the sanity check is skipped. For RR-type indices
        (BRR) this should be the Kraken mid AT the print's own timestamp, not
        the current live mid (a daily print can be >2% from live spot after
        normal market moves; see OPS #2954).
    now:
        Current UTC time (injectable for tests).
    max_age_s:
        Maximum acceptable age in seconds. Per spec: 36 h = 129_600 s.
    sanity_band:
        Maximum tolerated fractional deviation ``|BRR/spot − 1|``.
        Pre-registered at 2% (0.02) per spec.

    Returns
    -------
    str | None
        A human-readable rejection reason containing ``"stale"`` or
        ``"sanity"``, or ``None`` if the BRR passes all checks.
    """
    age_s = (now - brr.as_of).total_seconds()
    if age_s > max_age_s:
        return (
            f"stale: BRR is {age_s:.0f}s old (max {max_age_s:.0f}s), as_of={brr.as_of.isoformat()}"
        )

    if spot_price_cents is None:
        return None  # no contemporaneous spot — staleness checked, sanity skipped

    if spot_price_cents <= 0:
        return "sanity: spot_price_cents must be > 0"

    abs_delta_cents = abs(brr.value_cents - spot_price_cents)
    if abs_delta_cents > sanity_band * spot_price_cents:
        pct = abs_delta_cents / spot_price_cents
        return (
            f"sanity: BRR/spot deviation {pct:.4f} exceeds band {sanity_band:.4f} "
            f"(delta={abs_delta_cents}¢, BRR={brr.value_cents}¢, spot={spot_price_cents}¢)"
        )

    return None
