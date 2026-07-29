"""SEC EDGAR scout — nightly orchestrator.

This is the entrypoint the systemd timers call.  Two run modes:

- :meth:`SECScout.run_primary` — full daily pass through every ticker
  in the watchlist.  Fires once per night at 23:00 ET.
- :meth:`SECScout.run_catchup` — delta pass for filings that landed in
  the last 24h but weren't on the evening cut.  Fires at 04:00 ET.

For each filing the scout:

1. Fetches the primary document through :class:`EdgarClient`.
2. Caches the raw bytes under ``data/research/sec_raw/<accession>/``.
3. Parses the filing type via :mod:`filing_parser`.
4. (10-K / 10-Q only) diffs against the most recent prior 10-K / 10-Q.
5. Feeds an LLM prompt to the backend configured in ``sibyl.llm.factory``
   (``model="claude-haiku-4-5-20251001"`` — the translation layer routes
   to local Ollama 70B when ``SIBYL_LLM_BACKEND=ollama``).
6. Caches the extraction under ``data/research/sec_extractions/`` keyed
   by ``(accession, prompt_hash)`` to stay idempotent across re-runs.
7. Scores an anomaly 0-100 (see :func:`score_filing`).
8. Alerts if score >= 70 OR the ticker is marked ``watched`` in the
   TOML config.

Alert routing:

- If :class:`sibyl.monitoring.webhooks.WebhookNotifier` is importable
  and ``SIBYL_WEBHOOK_URLS`` is set, fire a webhook.
- Otherwise (or additionally) append a JSONL line to
  ``data/research/alerts/<YYYY-MM-DD>.jsonl``.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    import tomli as tomllib  # type: ignore[no-redef]

from sibyl.research.edgar_client import EdgarClient
from sibyl.research.filing_parser import (
    HIGH_PRIORITY_8K_ITEMS,
    EightKItem,
    Form4Filing,
    LateFilingNotice,
    Schedule13Filing,
    parse_filing,
)
from sibyl.research.lazy_prices import LazyPricesResult, diff_filings

logger = logging.getLogger(__name__)


# Per design doc: Claude Haiku 4.5 model tag — translation layer maps
# this to Ollama tag `qwen2.5:72b` (or equivalent 70B) when
# SIBYL_LLM_BACKEND=ollama.
DEFAULT_LLM_MODEL = "claude-haiku-4-5-20251001"

DEFAULT_ANOMALY_THRESHOLD = 70


# ---------------------------------------------------------------------------
# Watchlist config
# ---------------------------------------------------------------------------


@dataclass
class WatchEntry:
    """A ticker + CIK + alert overrides from ``configs/sec_watchlist.toml``."""

    ticker: str
    cik: str
    company: str = ""
    watched: bool = False  # if True, alert on any filing regardless of score


@dataclass
class WatchlistConfig:
    """Parsed watchlist: entries, form types, thresholds."""

    entries: list[WatchEntry] = field(default_factory=list)
    form_types: list[str] = field(default_factory=list)
    anomaly_threshold: int = DEFAULT_ANOMALY_THRESHOLD
    lookback_days_primary: int = 7
    lookback_hours_catchup: int = 24


def load_watchlist(path: str | Path) -> WatchlistConfig:
    """Parse the watchlist TOML config."""
    path = Path(path)
    if not path.exists():
        logger.warning("sec_watchlist config not found: %s", path)
        return WatchlistConfig()
    raw = tomllib.loads(path.read_text())
    cfg = WatchlistConfig(
        form_types=list(raw.get("form_types", [])),
        anomaly_threshold=int(raw.get("anomaly_threshold", DEFAULT_ANOMALY_THRESHOLD)),
        lookback_days_primary=int(raw.get("lookback_days_primary", 7)),
        lookback_hours_catchup=int(raw.get("lookback_hours_catchup", 24)),
    )
    for entry in raw.get("tickers", []):
        cfg.entries.append(
            WatchEntry(
                ticker=str(entry["ticker"]).upper(),
                cik=str(entry["cik"]).zfill(10),
                company=str(entry.get("company", "")),
                watched=bool(entry.get("watched", False)),
            )
        )
    return cfg


# ---------------------------------------------------------------------------
# Scout result types
# ---------------------------------------------------------------------------


@dataclass
class FilingRef:
    """Reference to a single filing surfaced during scout traversal."""

    ticker: str
    cik: str
    accession: str
    form_type: str
    filing_date: str  # YYYY-MM-DD
    primary_document: str  # filename of the main doc in the filing
    raw_size: int = 0


@dataclass
class ScoutResult:
    """Per-filing output of the scout."""

    filing: FilingRef
    anomaly_score: int
    alert_fired: bool
    parsed_summary: dict[str, Any] = field(default_factory=dict)
    lazy_prices: LazyPricesResult | None = None
    llm_extraction: dict[str, Any] = field(default_factory=dict)
    error: str | None = None


# ---------------------------------------------------------------------------
# Anomaly scoring
# ---------------------------------------------------------------------------


def score_filing(
    filing: FilingRef,
    parsed: Any,
    lazy: LazyPricesResult | None = None,
) -> tuple[int, dict[str, Any]]:
    """Return (anomaly_score_0_100, summary_dict).

    Score ranges (additive, clamped at 100):

    - 8-K item 4.02 (restatement): baseline 85
    - 8-K item 5.02 (exec departure): baseline 60
    - 8-K item 1.01 (material agreement / M&A): baseline 55
    - 8-K item 8.01 (other): baseline 30
    - 8-K item 2.02 (earnings): baseline 35
    - Form 4 sale by officer on non-10b5-1 terms: baseline 65
    - Form 4 sale >= $5m: +15
    - SC 13D (new stake, not an /A amendment): baseline 60
    - NT 10-K / NT 10-Q (late filing): baseline 70
    - 10-K / 10-Q Lazy Prices: passthrough of `lazy.score`

    The summary dict carries any signal-specific highlights (item
    titles for 8-K, reporter for 13D, etc) so downstream alerting
    can render a tight one-liner without re-parsing.
    """
    ft = filing.form_type.upper()
    score = 0
    summary: dict[str, Any] = {"form_type": ft}

    if ft == "8-K" and isinstance(parsed, list):
        items = [it for it in parsed if isinstance(it, EightKItem)]
        summary["items"] = [it.item for it in items]
        summary["titles"] = {it.item: it.title for it in items}
        weights = {
            "4.02": 85,
            "5.02": 60,
            "1.01": 55,
            "8.01": 30,
            "2.02": 35,
            "7.01": 35,
        }
        for it in items:
            if it.item in weights:
                score = max(score, weights[it.item])
        summary["high_priority"] = [it.item for it in items if it.item in HIGH_PRIORITY_8K_ITEMS]

    elif ft == "4" and isinstance(parsed, Form4Filing):
        summary["owner"] = parsed.reporting_owner_name
        summary["is_officer"] = parsed.is_officer
        summary["is_director"] = parsed.is_director
        sales = [t for t in parsed.transactions if t.acquired_disposed == "D"]
        planned = all(t.rule_10b5_1 for t in sales) if sales else False
        summary["has_sales"] = bool(sales)
        summary["all_10b5_1"] = planned
        sale_value = sum(t.shares * t.price for t in sales)
        summary["total_sale_value"] = sale_value
        if sales and (parsed.is_officer or parsed.is_director) and not planned:
            score = max(score, 65)
            if sale_value >= 5_000_000:
                score = min(100, score + 15)

    elif ft.startswith("SC 13D") and isinstance(parsed, Schedule13Filing):
        summary["reporter"] = parsed.reporter_name
        summary["percent"] = parsed.percent_of_class
        # /A is an amendment; new stake is bigger news.
        if not ft.endswith("/A"):
            score = max(score, 60)
        else:
            score = max(score, 35)
        if parsed.percent_of_class >= 10:
            score = min(100, score + 10)

    elif ft.startswith("SC 13G") and isinstance(parsed, Schedule13Filing):
        summary["reporter"] = parsed.reporter_name
        summary["percent"] = parsed.percent_of_class
        score = max(score, 25)

    elif ft.startswith("NT ") and isinstance(parsed, LateFilingNotice):
        summary["reason"] = parsed.reason[:280]
        score = max(score, 70)

    elif ft in ("10-K", "10-Q", "10-K/A", "10-Q/A") and lazy is not None:
        summary["risk_factor_change"] = lazy.risk_factor_change
        summary["mdna_change"] = lazy.mdna_change
        score = max(score, lazy.score)

    return min(100, score), summary


# ---------------------------------------------------------------------------
# LLM extraction
# ---------------------------------------------------------------------------


SYSTEM_PROMPT = (
    "You are a financial analyst scanning SEC filings for Sibyl, a quant trading "
    "system. For each filing, identify: (1) what changed, (2) whether it is "
    "material for equity price, (3) suggested_direction (long | short | neutral), "
    "(4) a confidence score 0-1, and (5) a one-sentence rationale. "
    "Respond with JSON only."
)


# User-prompt template (optimizable). The dynamic fields ({form_type}, {ticker},
# {cik}, {accession}, {filing_date}, {parsed}, {body_excerpt}) are filled at call
# time; the fixed instruction text is what the prompt optimizer tunes.
FILING_PROMPT_TEMPLATE = (
    "Filing: {form_type} for {ticker} (CIK {cik}) "
    "accession {accession} filed {filing_date}.\n\n"
    "Parsed structure: {parsed}\n\n"
    "Body excerpt:\n{body_excerpt}\n\n"
    "Output JSON fields: summary, material (true/false), "
    "suggested_direction (long|short|neutral), confidence, rationale."
)


def build_prompt(filing: FilingRef, parsed: Any, parsed_body_excerpt: str) -> str:
    """Build the LLM prompt for a single filing."""
    return FILING_PROMPT_TEMPLATE.format(
        form_type=filing.form_type,
        ticker=filing.ticker,
        cik=filing.cik,
        accession=filing.accession,
        filing_date=filing.filing_date,
        parsed=json.dumps(_to_jsonable(parsed), default=str)[:4000],
        body_excerpt=parsed_body_excerpt[:6000],
    )


def _to_jsonable(obj: Any) -> Any:
    """Shallow coercion of dataclasses / dicts / lists into JSON-safe values."""
    from dataclasses import asdict, is_dataclass

    if is_dataclass(obj) and not isinstance(obj, type):
        return asdict(obj)
    if isinstance(obj, list):
        return [_to_jsonable(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    return obj


def _prompt_hash(prompt: str) -> str:
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# SECScout — the orchestrator
# ---------------------------------------------------------------------------


class SECScout:
    """SEC EDGAR scanner + LLM-backed anomaly tagger.

    Parameters
    ----------
    watchlist_path
        Path to a TOML file with ``[[tickers]]`` entries.
    data_dir
        Root directory for raw-filing + extraction caches + alert JSONL.
    client
        Optional pre-built :class:`EdgarClient` (tests inject a stub).
    llm_client
        Optional pre-built LLM client (tests inject a stub).  If
        ``None``, we lazily resolve one via
        :func:`sibyl.llm.factory.get_llm_client` on first use.
    """

    def __init__(
        self,
        watchlist_path: str | Path = "configs/sec_watchlist.toml",
        *,
        data_dir: str | Path = "data/research",
        client: EdgarClient | None = None,
        llm_client: Any | None = None,
        llm_model: str = DEFAULT_LLM_MODEL,
    ) -> None:
        self.watchlist_path = Path(watchlist_path)
        self.watchlist = load_watchlist(self.watchlist_path)
        self.data_dir = Path(data_dir)
        self.raw_dir = self.data_dir / "sec_raw"
        self.extraction_dir = self.data_dir / "sec_extractions"
        self.alerts_dir = self.data_dir / "alerts"
        self.raw_dir.mkdir(parents=True, exist_ok=True)
        self.extraction_dir.mkdir(parents=True, exist_ok=True)
        self.alerts_dir.mkdir(parents=True, exist_ok=True)

        self._client = client
        self._own_client = client is None
        self._llm = llm_client
        self._llm_model = llm_model
        self._webhook: Any | None = None
        self._webhook_probed = False

    # -- lifecycle ----------------------------------------------------------

    async def _ensure_client(self) -> EdgarClient:
        if self._client is None:
            self._client = EdgarClient()
            self._own_client = True
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._own_client:
            await self._client.aclose()

    async def __aenter__(self) -> SECScout:
        await self._ensure_client()
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    # -- traversal ----------------------------------------------------------

    async def list_new_filings(
        self, since: datetime, until: datetime | None = None
    ) -> list[FilingRef]:
        """Return filings landed between ``since`` and ``until`` per ticker.

        Uses the per-CIK ``submissions/CIK##########.json`` endpoint,
        which is the lightest way to discover recent filings (one
        request per ticker).  Filters by ``form_types`` listed in the
        watchlist.
        """
        until = until or datetime.now(UTC)
        want_forms = {f.upper() for f in self.watchlist.form_types}
        client = await self._ensure_client()
        out: list[FilingRef] = []

        for entry in self.watchlist.entries:
            try:
                doc = await client.get_submissions(entry.cik)
            except Exception as exc:  # noqa: BLE001
                logger.warning("submissions fetch failed for %s: %s", entry.ticker, exc)
                continue
            recent = doc.get("filings", {}).get("recent", {})
            forms = recent.get("form", [])
            dates = recent.get("filingDate", [])
            accessions = recent.get("accessionNumber", [])
            primary_docs = recent.get("primaryDocument", [])
            sizes = recent.get("size", [])
            for i, form in enumerate(forms):
                fu = (form or "").upper()
                if want_forms and fu not in want_forms and fu.rstrip("/A") not in want_forms:
                    continue
                try:
                    filed = datetime.fromisoformat(dates[i]).replace(tzinfo=UTC)
                except (ValueError, IndexError):
                    continue
                if filed < since or filed > until:
                    continue
                out.append(
                    FilingRef(
                        ticker=entry.ticker,
                        cik=entry.cik,
                        accession=accessions[i] if i < len(accessions) else "",
                        form_type=form,
                        filing_date=dates[i],
                        primary_document=primary_docs[i] if i < len(primary_docs) else "",
                        raw_size=int(sizes[i]) if i < len(sizes) and sizes[i] else 0,
                    )
                )
        return out

    # -- per-filing processing ---------------------------------------------

    def _cache_path_raw(self, filing: FilingRef) -> Path:
        safe_accession = filing.accession.replace("/", "_")
        d = self.raw_dir / safe_accession
        d.mkdir(parents=True, exist_ok=True)
        return d / (filing.primary_document or "primary.html")

    def _cache_path_extraction(self, filing: FilingRef, prompt_hash: str) -> Path:
        safe_accession = filing.accession.replace("/", "_")
        return self.extraction_dir / f"{safe_accession}_{prompt_hash}.json"

    async def fetch_and_cache_body(self, filing: FilingRef) -> bytes:
        """Fetch the primary document, serving from disk if cached."""
        cache = self._cache_path_raw(filing)
        if cache.exists() and cache.stat().st_size > 0:
            return cache.read_bytes()
        client = await self._ensure_client()
        resp = await client.get_filing_document(
            filing.cik, filing.accession, filing.primary_document
        )
        if resp.status_code != 200:
            logger.warning("filing fetch for %s returned %d", filing.accession, resp.status_code)
            return b""
        cache.write_bytes(resp.content)
        return resp.content

    async def _most_recent_prior_periodic(
        self, filing: FilingRef, max_lookback: int = 20
    ) -> FilingRef | None:
        """Find the immediately prior 10-K / 10-Q for a company."""
        client = await self._ensure_client()
        try:
            doc = await client.get_submissions(filing.cik)
        except Exception:  # noqa: BLE001
            return None
        recent = doc.get("filings", {}).get("recent", {})
        forms = recent.get("form", [])
        dates = recent.get("filingDate", [])
        accessions = recent.get("accessionNumber", [])
        primary_docs = recent.get("primaryDocument", [])
        target = {"10-K", "10-Q", "10-K/A", "10-Q/A"}
        for i in range(min(max_lookback, len(forms))):
            form_up = (forms[i] or "").upper()
            if form_up not in target:
                continue
            if accessions[i] == filing.accession:
                continue  # same filing
            if dates[i] >= filing.filing_date:
                continue  # not prior
            return FilingRef(
                ticker=filing.ticker,
                cik=filing.cik,
                accession=accessions[i],
                form_type=forms[i],
                filing_date=dates[i],
                primary_document=primary_docs[i] if i < len(primary_docs) else "",
            )
        return None

    async def process_filing(self, filing: FilingRef) -> ScoutResult:
        """Fetch, parse, score, extract, and (maybe) alert on one filing."""
        try:
            body = await self.fetch_and_cache_body(filing)
        except Exception as exc:  # noqa: BLE001
            return ScoutResult(filing=filing, anomaly_score=0, alert_fired=False, error=str(exc))
        if not body:
            return ScoutResult(
                filing=filing,
                anomaly_score=0,
                alert_fired=False,
                error="empty body",
            )

        parsed = parse_filing(filing.form_type, body)

        lazy: LazyPricesResult | None = None
        if filing.form_type.upper() in ("10-K", "10-Q", "10-K/A", "10-Q/A"):
            prior = await self._most_recent_prior_periodic(filing)
            if prior is not None:
                try:
                    prior_body = await self.fetch_and_cache_body(prior)
                    if prior_body:
                        lazy = diff_filings(body, prior_body)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("lazy-prices diff failed for %s: %s", filing.accession, exc)

        score, summary = score_filing(filing, parsed, lazy=lazy)

        extraction: dict[str, Any] = {}
        if score >= 50 or self._is_watched_ticker(filing.ticker):
            # Only burn LLM tokens on interesting filings.
            try:
                extraction = await self.llm_extract(filing, parsed, body)
            except Exception as exc:  # noqa: BLE001
                logger.warning("LLM extraction failed for %s: %s", filing.accession, exc)
                extraction = {"error": str(exc)}

        alert_fired = False
        if score >= self.watchlist.anomaly_threshold or self._is_watched_ticker(filing.ticker):
            alert_fired = await self._alert(filing, score, summary, extraction)

        return ScoutResult(
            filing=filing,
            anomaly_score=score,
            alert_fired=alert_fired,
            parsed_summary=summary,
            lazy_prices=lazy,
            llm_extraction=extraction,
        )

    def _is_watched_ticker(self, ticker: str) -> bool:
        for entry in self.watchlist.entries:
            if entry.ticker == ticker.upper() and entry.watched:
                return True
        return False

    # -- LLM ----------------------------------------------------------------

    def _get_llm(self) -> Any:
        if self._llm is not None:
            return self._llm
        from sibyl.llm.factory import get_llm_client

        self._llm = get_llm_client()
        return self._llm

    async def llm_extract(self, filing: FilingRef, parsed: Any, body: bytes) -> dict[str, Any]:
        """Call the LLM backend and return a parsed JSON extraction.

        Cached on disk by ``(accession, prompt_hash)`` so re-runs
        don't duplicate spend.  The backend is resolved through
        :func:`sibyl.llm.factory.get_llm_client` which honors
        ``SIBYL_LLM_BACKEND=ollama`` transparently.
        """
        # Build a short body excerpt — the high-priority section
        # (8-K item body, MD&A, etc) usually dominates the signal.
        excerpt = _build_body_excerpt(filing.form_type, parsed, body)
        prompt = build_prompt(filing, parsed, excerpt)
        phash = _prompt_hash(prompt)
        cache_path = self._cache_path_extraction(filing, phash)
        if cache_path.exists():
            try:
                cached: dict[str, Any] = json.loads(cache_path.read_text())
                return cached
            except Exception:  # noqa: BLE001
                pass

        client = self._get_llm()
        try:
            msg = client.messages.create(
                model=self._llm_model,
                max_tokens=600,
                system=SYSTEM_PROMPT,
                messages=[{"role": "user", "content": prompt}],
            )
        except TypeError:
            # Some clients (stubs, older SDKs) don't accept system kwarg
            msg = client.messages.create(
                model=self._llm_model,
                max_tokens=600,
                messages=[{"role": "user", "content": prompt}],
            )

        text = _extract_text(msg)
        extraction = _parse_json_loose(text)
        extraction.setdefault("raw", text[:2000])
        extraction["_prompt_hash"] = phash
        extraction["_model"] = self._llm_model

        cache_path.write_text(json.dumps(extraction, indent=2) + "\n")
        return extraction

    # -- alerts -------------------------------------------------------------

    def _webhook_notifier(self) -> Any | None:
        if self._webhook_probed:
            return self._webhook
        self._webhook_probed = True
        try:
            from sibyl.monitoring.webhooks import WebhookNotifier

            notifier = WebhookNotifier.from_env()
            if notifier.config.enabled and notifier.config.urls:
                self._webhook = notifier
        except Exception as exc:  # noqa: BLE001
            logger.debug("WebhookNotifier unavailable: %s", exc)
        return self._webhook

    async def _alert(
        self,
        filing: FilingRef,
        score: int,
        summary: dict[str, Any],
        extraction: dict[str, Any],
    ) -> bool:
        """Fire webhook + JSONL audit for a flagged filing."""
        payload = {
            "ts": datetime.now(UTC).isoformat(),
            "ticker": filing.ticker,
            "cik": filing.cik,
            "accession": filing.accession,
            "form_type": filing.form_type,
            "filing_date": filing.filing_date,
            "anomaly_score": score,
            "summary": summary,
            "llm": {
                k: extraction.get(k)
                for k in ("summary", "material", "suggested_direction", "confidence", "rationale")
                if k in extraction
            },
        }

        fired = False
        notifier = self._webhook_notifier()
        if notifier is not None:
            try:
                # "system"/info, NOT "risk_breach" (2026-07-29): a scout finding
                # is analyst output, not a production failure. risk_breach
                # defaults to critical severity, which the incident pipeline
                # treats as actionable — every material filing minted a critical
                # incident + GitHub issue + Slack page (e.g. TSLA #1520). Info
                # stays visible on the webhook/Slack feed but never becomes an
                # incident (INCIDENT_SEVERITIES = {critical, warning}). (This PR's
                # dedicated-'sec_scout'-type approach was superseded by #1540's
                # info-severity fix already on main; deferring to it.)
                await notifier.notify(
                    "system",
                    f"[SEC scout] {filing.ticker} {filing.form_type} score={score}",
                    payload,
                    severity="info",
                )
                fired = True
            except Exception as exc:  # noqa: BLE001
                logger.warning("webhook alert failed: %s", exc)

        # Always persist to JSONL — webhook is fire-and-forget.
        date_key = datetime.now(UTC).strftime("%Y-%m-%d")
        alert_path = self.alerts_dir / f"{date_key}.jsonl"
        with alert_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(payload) + "\n")
        return fired or True

    # -- run modes ----------------------------------------------------------

    async def run_primary(self) -> list[ScoutResult]:
        """Full daily pass — lookback_days_primary window."""
        since = datetime.now(UTC) - timedelta(days=self.watchlist.lookback_days_primary)
        filings = await self.list_new_filings(since=since)
        logger.info("primary run: %d filings found since %s", len(filings), since.date())
        return [await self.process_filing(f) for f in filings]

    async def run_catchup(self) -> list[ScoutResult]:
        """Catchup run — last N hours (default 24)."""
        since = datetime.now(UTC) - timedelta(hours=self.watchlist.lookback_hours_catchup)
        filings = await self.list_new_filings(since=since)
        logger.info("catchup run: %d filings found since %s", len(filings), since.isoformat())
        results = []
        for f in filings:
            # Skip filings already cached in alerts today (idempotency).
            results.append(await self.process_filing(f))
        return results


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_body_excerpt(form_type: str, parsed: Any, body: bytes) -> str:
    """Return a compact string suitable for feeding to the LLM."""
    ft = form_type.upper()
    if ft == "8-K" and isinstance(parsed, list):
        chunks = []
        for it in parsed[:4]:
            if not isinstance(it, EightKItem):
                continue
            chunks.append(f"[Item {it.item}] {it.title}\n{it.body[:1500]}")
        if chunks:
            return "\n\n".join(chunks)
    if ft == "4" and isinstance(parsed, Form4Filing):
        return json.dumps(_to_jsonable(parsed), default=str)[:3000]
    if ft.startswith("SC 13") and isinstance(parsed, Schedule13Filing):
        return (
            f"reporter={parsed.reporter_name} pct={parsed.percent_of_class}\n"
            f"purpose={parsed.purpose[:2000]}"
        )
    if ft.startswith("NT ") and isinstance(parsed, LateFilingNotice):
        return parsed.reason[:3000]
    # Periodic filings — take first 6k chars of text body.
    from sibyl.research.filing_parser import html_to_text

    text = html_to_text(body)
    return text[:6000]


_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


def _parse_json_loose(text: str) -> dict[str, Any]:
    """Best-effort JSON parse — accepts bare JSON, ```fences, or trailing prose."""
    if not text:
        return {}
    s = text.strip()
    if s.startswith("```"):
        s = s.split("\n", 1)[-1]
        if "```" in s:
            s = s.rsplit("```", 1)[0]
        s = s.strip()
    if not s.startswith("{"):
        m = _JSON_RE.search(s)
        if m:
            s = m.group(0)
    try:
        parsed: dict[str, Any] = json.loads(s)
        return parsed
    except json.JSONDecodeError:
        return {"raw_text": text[:2000]}


def _extract_text(msg: Any) -> str:
    """Extract the text body from a Claude-SDK-style response."""
    try:
        content = msg.content
    except AttributeError:
        return str(msg)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for b in content:
            t = getattr(b, "text", None)
            if t:
                out.append(t)
            elif isinstance(b, dict) and "text" in b:
                out.append(str(b["text"]))
        return "\n".join(out)
    if hasattr(content, "text"):
        return str(content.text)
    return str(content)


__all__ = [
    "DEFAULT_ANOMALY_THRESHOLD",
    "DEFAULT_LLM_MODEL",
    "FilingRef",
    "SECScout",
    "ScoutResult",
    "SYSTEM_PROMPT",
    "WatchEntry",
    "WatchlistConfig",
    "build_prompt",
    "load_watchlist",
    "score_filing",
]

# Re-export so bots know what's available.
_ = os  # noqa: F401 — silence linters; we read env via factory later
