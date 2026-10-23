"""The weather decision view for the hunt harness (PLAN §20, tau's rulings #2 and #8).

It turns the cycle's weather sandbox (``wx_quotes`` and ``wx_verdicts``, the tables
``scripts/hunt/build_packets.py`` exports into ``train.sqlite``) into the harness's
:class:`sibyl.research.hunt.Book` and outcomes, and can write them as the three JSONL files
``scripts/hunt/run_spec.py`` loads.

* **Snapshots.** One per distinct ``(ticker, quote_observed_at)``: ``yes_bid`` /
  ``yes_ask`` in cents and NO displayed size (the source records none), so sizes are 0.
* **Decisions.** One per quote (a ``wx_quotes`` row, deduplicated by ticker and instant),
  at ``decision_ts = quote_observed_at`` (weather's canonical anchor, offset 0), its
  ``cluster_key`` as the cluster (stamped by the builder under the packet's partition,
  :mod:`sibyl.research.hunt_clusters`; a row without one refuses) and its ONE ticker.
  ``features = {"ttc_h": {ticker: hours}, "series": ..., "target_date": ...}`` are that
  row's own fields (``ttc_h`` is the sandbox's hours from the quote to the local-standard
  day end), stamped ``features_as_of = quote_observed_at``.
  One ticker per decision: no other ticker's quote, earlier or later, is in the rule's view.
* **The fill is the harness's**: the spec's anchor implies the TRIGGER-quote fill
  (:func:`hunt.fills_at_trigger`), so the rule sees quotes observed at or before the
  decision (the latest is the trigger) and fills at the quote it traded. A later quote can
  change neither the decision nor the fill.
* **Outcomes.** ``wx_verdicts.venue_result`` ``yes`` / ``no`` -> ``YES`` / ``NO``; anything
  else is unsettled (left out and counted). ``build_view(..., verdicts=None)`` is
  outcome-blind.

The spec must be weather's canonical shape (:func:`hunt.decision_time_problems`, the one
check freeze and spec_validate also run), so the view refuses any other. The sandbox is
opened read-only (``mode=ro``); nothing here touches a database, the venue or the network.
A holdout or forward look builds from rows of the SAME columns (:func:`build_view` takes
rows); their reader is a separate PR.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from sibyl.research import hunt

Row = dict[str, Any]

#: The columns a quote SOURCE emits (the ledger export, the v4 replay); the packet builder
#: then stamps ``cluster_key`` (:mod:`sibyl.research.hunt_clusters`).
SOURCE_QUOTE_COLUMNS = (
    "prediction_id", "ticker", "event_ticker", "series", "target_date", "predicted_at",
    "quote_observed_at", "yes_bid", "yes_ask", "quote_age_s", "ttc_h",
)  # fmt: skip
QUOTE_COLUMNS = (*SOURCE_QUOTE_COLUMNS, "cluster_key")
VERDICT_COLUMNS = ("ticker", "event_ticker", "series", "target_date", "venue_result")
QUOTES_SQL = f"SELECT {', '.join(QUOTE_COLUMNS)} FROM wx_quotes ORDER BY prediction_id"
VERDICTS_SQL = f"SELECT {', '.join(VERDICT_COLUMNS)} FROM wx_verdicts ORDER BY ticker"
_SIDES = {"yes": "YES", "no": "NO"}


@dataclass
class WeatherView:
    book: hunt.Book
    outcomes: dict[str, str]
    census: dict[str, int] = field(default_factory=dict)


def check_spec(spec: Mapping[str, Any]) -> None:
    """SpecRefused unless the spec is weather's canonical decision_time and fill shape."""
    if spec.get("domain") != "weather":
        raise hunt.SpecRefused(f"domain {spec.get('domain')!r} is not weather")
    problems = hunt.decision_time_problems(spec)
    if problems:
        raise hunt.SpecRefused("; ".join(problems))


def _ts(raw: Any, what: str) -> datetime:
    try:
        t = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        raise hunt.SpecRefused(f"{what} {raw!r} is not an ISO timestamp") from None
    if t.tzinfo is None:
        raise hunt.SpecRefused(f"{what} {raw!r} has no zone")
    return t


def _count(census: dict[str, int], key: str) -> None:
    census[key] = census.get(key, 0) + 1


def build_view(
    spec: Mapping[str, Any],
    quotes: Iterable[Mapping[str, Any]],
    verdicts: Iterable[Mapping[str, Any]] | None,
) -> WeatherView:
    """The book (and, given ``verdicts``, the outcomes) from ``wx_quotes`` /
    ``wx_verdicts``-shaped rows. Pure and deterministic."""
    check_spec(spec)
    census: dict[str, int] = {}
    snaps: dict[tuple[str, datetime], hunt.Snapshot] = {}
    decisions: list[hunt.Decision] = []
    event_of: dict[str, str] = {}
    cluster_of: dict[str, str] = {}
    for q in sorted(quotes, key=lambda r: (str(r["ticker"]), str(r["quote_observed_at"]),
                                            str(r.get("prediction_id")))):  # fmt: skip
        _count(census, "quote_rows")
        ticker, event = str(q["ticker"]), str(q["event_ticker"])
        if event_of.setdefault(ticker, event) != event:
            raise hunt.SpecRefused(
                f"ticker {ticker} is in two events ({event_of[ticker]}, {event})"
            )
        cluster = q.get("cluster_key")
        if not isinstance(cluster, str) or not cluster:
            raise hunt.SpecRefused(f"quote of {ticker} has no cluster_key: {cluster!r}")
        if cluster_of.setdefault(ticker, cluster) != cluster:
            raise hunt.SpecRefused(
                f"ticker {ticker} is in two clusters ({cluster_of[ticker]}, {cluster})"
            )
        seen = _ts(q["quote_observed_at"], "quote_observed_at")
        snap = hunt.Snapshot(ticker, seen, q["yes_bid"], q["yes_ask"])
        prior = snaps.get((ticker, seen))
        if prior is not None:
            if prior != snap:
                raise hunt.SpecRefused(f"two different quotes of {ticker} at {seen.isoformat()}")
            _count(census, "duplicate_quote")  # the same quote, one decision
            continue
        snaps[(ticker, seen)] = snap
        ttc = {} if q.get("ttc_h") is None else {ticker: float(q["ttc_h"])}
        if not ttc:
            _count(census, "no_ttc_h")
        decisions.append(
            hunt.Decision(
                f"{ticker}@{seen.isoformat()}", seen, cluster, (ticker,),
                {"ttc_h": ttc, "series": str(q["series"]), "target_date": str(q["target_date"])},
                seen,
            )
        )  # fmt: skip
    census["decisions"] = len(decisions)
    outcomes: dict[str, str] = {}
    for v in verdicts if verdicts is not None else ():
        ticker = str(v["ticker"])
        side = _SIDES.get(str(v.get("venue_result") or "").strip().lower())
        if side is None:
            _count(census, "unsettled_verdicts")
            continue
        if outcomes.setdefault(ticker, side) != side:
            raise hunt.SpecRefused(f"ticker {ticker} has two venue results")
    return WeatherView(hunt.Book.build(decisions, snaps.values()), outcomes, census)


def read_sandbox(path: Path) -> tuple[list[Row], list[Row]]:
    """``(wx_quotes rows, wx_verdicts rows)`` from a sandbox SQLite, opened READ-ONLY."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    con = sqlite3.connect(uri, uri=True)
    try:
        con.row_factory = sqlite3.Row
        quotes = [dict(r) for r in con.execute(QUOTES_SQL)]
        verdicts = [dict(r) for r in con.execute(VERDICTS_SQL)]
    finally:
        con.close()
    return quotes, verdicts


def train_book(spec: Mapping[str, Any], path: Path) -> tuple[hunt.Book, dict[str, str]]:
    """The TRAIN book and its outcomes from the cycle's ``train.sqlite``."""
    view = build_view(spec, *read_sandbox(path))
    return view.book, view.outcomes


def r_train(spec: Mapping[str, Any], rule: hunt.Rule, path: Path) -> float | None:
    """:func:`hunt.train_estimate` of ``rule`` on the sandbox at ``path``: net cents per
    settled contract, None when nothing settles. Read-only."""
    return hunt.train_estimate(spec, rule, *train_book(spec, path))


def _jsonl(path: Path, rows: Iterable[Row]) -> Path:
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
    return path


def write_view(view: WeatherView, out_dir: Path, *, with_outcomes: bool = False) -> dict[str, Path]:
    """``decisions.jsonl``, ``snapshots.jsonl`` (no size fields) and ``census.json`` under
    ``out_dir`` in ``run_spec.load_book``'s schema; ``outcomes.jsonl`` only when asked."""
    out_dir.mkdir(parents=True, exist_ok=True)
    out = {
        "decisions": _jsonl(out_dir / "decisions.jsonl", (
            {"decision_id": d.decision_id, "decision_ts": d.decision_ts.isoformat(),
             "cluster": d.cluster, "tickers": list(d.tickers), "features": dict(d.features),
             "features_as_of": d.features_as_of.isoformat() if d.features_as_of else None}
            for d in view.book.decisions
        )),
        "snapshots": _jsonl(out_dir / "snapshots.jsonl", (
            {"ticker": s.ticker, "observed_at": s.observed_at.isoformat(),
             "yes_bid": s.yes_bid, "yes_ask": s.yes_ask}
            for t in sorted(view.book.snapshots) for s in view.book.snapshots[t]
        )),
    }  # fmt: skip
    if with_outcomes:
        out["outcomes"] = _jsonl(
            out_dir / "outcomes.jsonl",
            ({"ticker": t, "settled_side": s} for t, s in sorted(view.outcomes.items())),
        )
    census = out_dir / "census.json"
    census.write_text(json.dumps(view.census, indent=1, sort_keys=True) + "\n")
    out["census"] = census
    return out
