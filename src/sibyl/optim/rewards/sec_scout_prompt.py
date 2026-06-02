"""Reward bundle + eval-panel builder for the SEC-scout materiality prompt.

Fitness = **event study**: Spearman of the scout's signed conviction
(``confidence × direction_sign``) vs the filing's post-filing N-day return, across
historical filings. A material, correctly-directioned call should line up with the
realized move.

Replays ``sec_scout.SYSTEM_PROMPT`` + ``FILING_PROMPT_TEMPLATE`` standalone (no
async-consumer refactor): build the prompt → ``{material, suggested_direction,
confidence}`` → signed conviction → correlate with the post-filing return.

Data caveat: filing **bodies are not persisted** — ``data/equities/filings/<T>.parquet``
holds only ``{date, form_type, accession, url}``. So ``build_panel`` fetches the
bodies via ``fetch_fn(url) → text``, which defaults to :func:`make_edgar_fetch_fn`
(rate-limited, proper SEC User-Agent, HTML→text, on-disk cache); inject a fake in
tests. Only a bounded, recent, material set of filings is fetched (form-type
filter + post-filing-return availability + ``max_filings`` cap), never the full
multi-thousand corpus. ``prices/`` gives the post-filing return. The pure
:func:`assemble_panel` + :func:`_eligible_filings` are unit-tested with synthetic
data; the network fetch is exercised only against the real SEC at build time.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from sibyl.optim.candidate import Trace
from sibyl.optim.evaluator import ScoreResult
from sibyl.optim.gates import StructuralReport
from sibyl.optim.rewards import RewardBundle

logger = logging.getLogger(__name__)

DEFAULT_DATA_REL = "data/equities"
DEFAULT_PANEL_REL = "data/optim/sec_scout_prompt_eval_panel.parquet"
DEFAULT_CACHE_REL = "data/optim/sec_filing_cache"
DEFAULT_HORIZON_DAYS = 5  # 8-K material events move price quickly
DEFAULT_HOLDOUT_FRACTION = 0.3
DEFAULT_BODY_CHAR_CAP = 6000
# Panel-build caps: only fetch a bounded, recent, material set of filings rather
# than every persisted filing (hundreds of tickers × ~9 each = thousands).
DEFAULT_MAX_FILINGS = 300
DEFAULT_FORM_TYPES: tuple[str, ...] = ("8-K",)  # material events — the scout's focus
_SMOKE_N = 5
_PANEL_COLUMNS = [
    "ticker",
    "accession",
    "filing_date",
    "form_type",
    "cik",
    "filing_text",
    "fwd_return",
]
_DIR_SIGN = {"long": 1.0, "short": -1.0, "neutral": 0.0}

# (system, user) -> raw model text.
LlmFn = Callable[[str, str], str]


@dataclass(frozen=True)
class SecEvalRecord:
    ticker: str
    accession: str
    filing_date: str
    form_type: str
    cik: str
    filing_text: str
    fwd_return: float


def prompts_from_value(value: dict[str, str]) -> tuple[str, str]:
    """Return (system, filing_template) from the optimizer's value dict."""
    return value["SYSTEM_PROMPT"], value["FILING_PROMPT_TEMPLATE"]


def _strip_fences(text: str) -> str:
    t = (text or "").strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()


def _run_scout(
    system: str, template: str, record: SecEvalRecord, llm_fn: LlmFn, *, body_char_cap: int
) -> dict[str, Any] | None:
    try:
        user = template.format(
            form_type=record.form_type,
            ticker=record.ticker,
            cik=record.cik,
            accession=record.accession,
            filing_date=record.filing_date,
            parsed="{}",
            body_excerpt=record.filing_text[:body_char_cap],
        )
    except (KeyError, IndexError, ValueError):
        return None
    raw = llm_fn(system, user)
    try:
        data = json.loads(_strip_fences(raw))
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _signed_conviction(data: dict[str, Any]) -> float | None:
    direction = str(data.get("suggested_direction", "")).lower()
    conf = data.get("confidence")
    if direction not in _DIR_SIGN or not isinstance(conf, (int, float)):
        return None
    c = max(0.0, min(1.0, float(conf)))
    return c * _DIR_SIGN[direction]


def split_by_date(
    records: Sequence[SecEvalRecord], *, holdout_fraction: float
) -> tuple[list[SecEvalRecord], list[SecEvalRecord]]:
    dates = sorted({r.filing_date for r in records})
    if len(dates) < 2:
        return list(records), []
    n_hold = max(1, round(holdout_fraction * len(dates)))
    holdout_dates = set(dates[-n_hold:])
    train = [r for r in records if r.filing_date not in holdout_dates]
    holdout = [r for r in records if r.filing_date in holdout_dates]
    return train, holdout


def _score_records(
    records: Sequence[SecEvalRecord],
    system: str,
    template: str,
    llm_fn: LlmFn,
    *,
    body_char_cap: int,
) -> ScoreResult:
    from sibyl.trading.festina._stats import rank_correlation

    convs: list[float] = []
    rets: list[float] = []
    traces: list[Trace] = []
    for r in records:
        data = _run_scout(system, template, r, llm_fn, body_char_cap=body_char_cap)
        signed = _signed_conviction(data) if data is not None else None
        ok = signed is not None
        convs.append(signed if signed is not None else 0.0)
        rets.append(r.fwd_return)
        traces.append(
            Trace(
                item_id=f"{r.ticker}:{r.accession}",
                ok=ok,
                score=signed if signed is not None else 0.0,
                detail={} if ok else {"output": data},
            )
        )
    rc = rank_correlation(convs, rets) if len(convs) >= 2 else None
    return ScoreResult(reward=float(rc) if rc is not None else 0.0, traces=tuple(traces))


def _default_llm(system: str, user: str) -> str:
    from sibyl.llm.factory import get_llm_client

    client = get_llm_client()
    resp = client.messages.create(
        model="claude-haiku-4-5-20251001",
        max_tokens=512,
        temperature=0.0,
        system=system,
        messages=[{"role": "user", "content": user}],
    )
    return str(getattr(resp.content[0], "text", "") or "")


def build_reward_from_records(
    records: Sequence[SecEvalRecord],
    *,
    llm_fn: LlmFn | None = None,
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
    body_char_cap: int = DEFAULT_BODY_CHAR_CAP,
) -> RewardBundle:
    run_llm = llm_fn or _default_llm
    train, holdout = split_by_date(records, holdout_fraction=holdout_fraction)
    smoke_items = list(train[:_SMOKE_N]) or list(records[:_SMOKE_N])

    def score_fn(value: dict[str, str], items: Sequence[Any]) -> ScoreResult:
        system, template = prompts_from_value(value)
        return _score_records(list(items), system, template, run_llm, body_char_cap=body_char_cap)

    def smoke_eval_fn(value: dict[str, str]) -> StructuralReport:
        system, template = prompts_from_value(value)
        n_ok = 0
        failures: list[dict[str, Any]] = []
        for r in smoke_items:
            data = _run_scout(system, template, r, run_llm, body_char_cap=body_char_cap)
            if data is not None and _signed_conviction(data) is not None:
                n_ok += 1
            else:
                failures.append({"accession": r.accession})
        return StructuralReport(len(smoke_items), n_ok, tuple(failures))

    return RewardBundle(
        score_fn=score_fn,
        eval_items=train,
        holdout_items=holdout,
        smoke_eval_fn=smoke_eval_fn,
    )


# ── pure assembly ──────────────────────────────────────────────────────


def assemble_panel(
    *,
    filings: dict[str, pd.DataFrame],
    prices: dict[str, pd.DataFrame],
    texts: dict[str, str],
    horizon_days: int = DEFAULT_HORIZON_DAYS,
) -> list[SecEvalRecord]:
    """Pair each filing (with fetched text) to its post-filing return (pure)."""
    records: list[SecEvalRecord] = []
    for ticker in sorted(set(filings) & set(prices)):
        fdf, pdf = filings[ticker], prices[ticker]
        for _, frow in fdf.iterrows():
            accession = str(frow.get("accession_number") or frow.get("accession") or "")
            text = texts.get(accession, "")
            if not text:
                continue
            fdate = pd.to_datetime(frow["date"])
            at = pdf[pdf["date"] <= fdate]
            after = pdf[pdf["date"] >= fdate + pd.Timedelta(days=horizon_days)]
            if at.empty or after.empty:
                continue
            base = float(at.iloc[-1]["close"])
            if base <= 0:
                continue
            records.append(
                SecEvalRecord(
                    ticker=ticker,
                    accession=accession,
                    filing_date=fdate.date().isoformat(),
                    form_type=str(frow.get("form_type", "")),
                    cik=str(frow.get("cik", "")),
                    filing_text=text,
                    fwd_return=float(after.iloc[0]["close"]) / base - 1.0,
                )
            )
    return records


def records_to_df(records: Sequence[SecEvalRecord]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "ticker": r.ticker,
                "accession": r.accession,
                "filing_date": r.filing_date,
                "form_type": r.form_type,
                "cik": r.cik,
                "filing_text": r.filing_text,
                "fwd_return": r.fwd_return,
            }
            for r in records
        ],
        columns=_PANEL_COLUMNS,
    )


def df_to_records(df: pd.DataFrame) -> list[SecEvalRecord]:
    return [
        SecEvalRecord(
            ticker=str(r["ticker"]),
            accession=str(r["accession"]),
            filing_date=str(r["filing_date"]),
            form_type=str(r["form_type"]),
            cik=str(r["cik"]),
            filing_text=str(r["filing_text"] or ""),
            fwd_return=float(r["fwd_return"]),
        )
        for _, r in df.iterrows()
    ]


def panel_hash(records: Sequence[SecEvalRecord]) -> str:
    keys = sorted(f"{r.accession}:{r.fwd_return:.6f}" for r in records)
    return hashlib.sha1("\n".join(keys).encode("utf-8")).hexdigest()[:12]


def make_edgar_fetch_fn(
    *,
    cache_dir: Path | str | None = None,
    min_interval_s: float = 0.15,
    timeout_s: float = 20.0,
    char_cap: int = 20_000,
) -> Callable[[str], str]:
    """A polite, rate-limited SEC EDGAR fetcher: ``url -> plain text``.

    Honors EDGAR fair-use (≤10 req/s — we self-throttle to ~7/s — and the
    required ``User-Agent`` from :func:`sibyl.research.edgar_client.build_user_agent`),
    strips HTML to text with BeautifulSoup, and (optionally) caches each
    document to ``cache_dir`` so re-runs and partial failures don't re-fetch.
    """
    import time

    import httpx
    from bs4 import BeautifulSoup

    from sibyl.research.edgar_client import build_user_agent

    cache = Path(cache_dir) if cache_dir is not None else None
    if cache is not None:
        cache.mkdir(parents=True, exist_ok=True)
    client = httpx.Client(
        headers={"User-Agent": build_user_agent()}, timeout=timeout_s, follow_redirects=True
    )
    last_fetch = [0.0]

    def fetch(url: str) -> str:
        cache_path = None
        if cache is not None:
            cache_path = cache / (hashlib.sha1(url.encode("utf-8")).hexdigest() + ".txt")
            if cache_path.is_file():
                return cache_path.read_text()
        elapsed = time.monotonic() - last_fetch[0]
        if elapsed < min_interval_s:
            time.sleep(min_interval_s - elapsed)
        last_fetch[0] = time.monotonic()
        resp = client.get(url)
        resp.raise_for_status()
        text = str(BeautifulSoup(resp.text, "html.parser").get_text(" ", strip=True))[:char_cap]
        if cache_path is not None:
            cache_path.write_text(text)
        return text

    return fetch


def _eligible_filings(
    filings: dict[str, pd.DataFrame],
    prices: dict[str, pd.DataFrame],
    *,
    horizon_days: int,
    form_types: tuple[str, ...] | None,
    max_filings: int,
) -> list[tuple[pd.Timestamp, str, str, str]]:
    """Pick (date, ticker, accession, url) for filings worth fetching: right form
    type AND a post-filing return is available. Newest first, capped."""
    out: list[tuple[pd.Timestamp, str, str, str]] = []
    for ticker in sorted(set(filings) & set(prices)):
        pdf = prices[ticker]
        for _, row in filings[ticker].iterrows():
            ft = str(row.get("form_type", ""))
            if form_types and not any(ft.startswith(t) for t in form_types):
                continue
            acc = str(row.get("accession_number") or "")
            url = str(row.get("primary_document_url") or "")
            if not acc or not url:
                continue
            fdate = row["date"]
            at = pdf[pdf["date"] <= fdate]
            after = pdf[pdf["date"] >= fdate + pd.Timedelta(days=horizon_days)]
            if at.empty or after.empty:
                continue
            out.append((fdate, ticker, acc, url))
    out.sort(key=lambda t: t[0], reverse=True)  # newest first
    return out[:max_filings]


def build_panel(
    *,
    repo_dir: Path | str,
    fetch_fn: Callable[[str], str] | None = None,
    data_dir: Path | str | None = None,
    horizon_days: int = DEFAULT_HORIZON_DAYS,
    max_filings: int = DEFAULT_MAX_FILINGS,
    form_types: tuple[str, ...] | None = DEFAULT_FORM_TYPES,
    cache_dir: Path | str | None = None,
) -> Path:
    """Select a bounded set of filings, fetch their bodies, and freeze the panel.

    Filing bodies are not persisted (the filings parquet holds only the SEC URL),
    so ``fetch_fn(url) -> text`` provides them. It defaults to
    :func:`make_edgar_fetch_fn` (rate-limited, UA'd, cached); inject a fake in
    tests. Only filings with the right form type AND an available post-filing
    return are fetched (newest first, capped at ``max_filings``) — never the full
    multi-thousand filing corpus.
    """
    repo_dir = Path(repo_dir)
    data = Path(data_dir) if data_dir is not None else repo_dir / DEFAULT_DATA_REL
    if fetch_fn is None:
        fetch_fn = make_edgar_fetch_fn(
            cache_dir=cache_dir if cache_dir is not None else repo_dir / DEFAULT_CACHE_REL
        )

    filings: dict[str, pd.DataFrame] = {}
    prices: dict[str, pd.DataFrame] = {}
    for p in sorted((data / "filings").glob("*.parquet")):
        df = pd.read_parquet(p)
        df["date"] = pd.to_datetime(df["date"], utc=True).dt.tz_localize(None)
        filings[p.stem] = df
    for p in sorted((data / "prices").glob("*.parquet")):
        df = pd.read_parquet(p, columns=["date", "close"])
        df["date"] = pd.to_datetime(df["date"], utc=True).dt.tz_localize(None)
        prices[p.stem] = df.sort_values("date")

    eligible = _eligible_filings(
        filings, prices, horizon_days=horizon_days, form_types=form_types, max_filings=max_filings
    )
    if not eligible:
        raise ValueError("no eligible filings (form-type + post-filing return) to build a panel")

    texts: dict[str, str] = {}
    for _, _ticker, acc, url in eligible:
        try:
            texts[acc] = fetch_fn(url)
        except Exception as exc:  # noqa: BLE001 — skip unfetchable filings
            logger.warning("sec build_panel: fetch failed for %s: %s", acc, exc)

    records = assemble_panel(filings=filings, prices=prices, texts=texts, horizon_days=horizon_days)
    if not records:
        raise ValueError("assemble_panel produced no records (all fetches failed?)")
    out = repo_dir / DEFAULT_PANEL_REL
    out.parent.mkdir(parents=True, exist_ok=True)
    records_to_df(records).to_parquet(out, index=False)
    logger.info(
        "sec build_panel: %d filings (of %d eligible) -> %s (hash=%s)",
        len(records),
        len(eligible),
        out,
        panel_hash(records),
    )
    return out


def build_reward(
    *,
    repo_dir: Path | str,
    panel_path: Path | str | None = None,
    llm_fn: LlmFn | None = None,
    holdout_fraction: float = DEFAULT_HOLDOUT_FRACTION,
) -> RewardBundle:
    repo_dir = Path(repo_dir)
    path = Path(panel_path) if panel_path is not None else repo_dir / DEFAULT_PANEL_REL
    if not path.is_file():
        raise FileNotFoundError(
            f"eval panel not found at {path} — run `sibyl optimize build-panel "
            f"sec_scout_prompt` first (needs a filing-body fetcher)"
        )
    records = df_to_records(pd.read_parquet(path))
    return build_reward_from_records(records, llm_fn=llm_fn, holdout_fraction=holdout_fraction)


__all__ = [
    "SecEvalRecord",
    "assemble_panel",
    "build_panel",
    "build_reward",
    "build_reward_from_records",
    "df_to_records",
    "make_edgar_fetch_fn",
    "panel_hash",
    "prompts_from_value",
    "records_to_df",
    "split_by_date",
]
