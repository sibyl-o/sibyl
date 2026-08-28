"""E1-OP-4 code generator. Extracts the feature-assembly blocks from trainer.py
VERBATIM (content-anchored slices, uniform dedent) into equity_feature_assembly.py.
See module docstring in the generated file for the transform list.
"""

import re

TRAINER = "src/sibyl/domains/equities/trainer.py"
OUT = "src/sibyl/domains/equities/equity_feature_assembly.py"

lines = open(TRAINER).read().split("\n")


def find_one(needle, lo=1, hi=None):
    hi = hi or len(lines)
    hits = [i + 1 for i in range(lo - 1, hi) if needle in lines[i]]
    assert len(hits) == 1, f"{needle!r}: expected 1 hit, got {hits}"
    return hits[0]


def sl(a, b):
    return "\n".join(lines[a - 1 : b])


def dedent(block, n):
    out = []
    for ln in block.split("\n"):
        if ln.strip() == "":
            out.append("")
        else:
            assert ln[:n].strip() == "", f"bad dedent({n}) on: {ln!r}"
            out.append(ln[n:])
    return "\n".join(out)


def indent(block, n):
    pad = " " * n
    return "\n".join((pad + ln if ln.strip() else "") for ln in block.split("\n"))


# --- region boundaries (assert anchors unique) ---
setup_a = find_one("        # UW market-wide tide (single file, not per-ticker). Loaded once")
setup_b = find_one('            logger.debug("Regime features unavailable", exc_info=True)')
frames_a = find_one("            fundamentals = store.load_fundamentals(ticker)")
frames_b = find_one("                financial_scores_df = pd.DataFrame()", lo=frames_a)
body_a = find_one("                # Filter data up to this date for point-in-time correctness")
body_b = find_one(
    "                    pass  # GKX features are optional; extractor features suffice"
)
print(f"GEN setup={setup_a}..{setup_b} frames={frames_a}..{frames_b} body={body_a}..{body_b}")

# cross-ticker peer pre-calc loop (populates ticker_peers/rets/pe)
peer_a = find_one("        for t in tickers:", lo=988)
peer_b = find_one('                ticker_peers[t] = peers_df["peer"].tolist()')
peer_loop = dedent(sl(peer_a, peer_b), 8)

setup = dedent(sl(setup_a, setup_b), 8)
frames = dedent(sl(frames_a, frames_b), 12)
body = dedent(sl(body_a, body_b), 16)

# ---- transforms ----
setup_t = setup.replace("self.config", "config")
assert "self." not in setup_t, "setup still has self."

frame_names = [
    "fundamentals",
    "earnings",
    "insider",
    "analyses",
    "news_df",
    "institutional_df",
    "short_df",
    "estimates_df",
    "options_df",
    "congressional_df",
    "grades_df",
    "growth_df",
    "uw_flow_df",
    "uw_congressional_df",
    "uw_insider_df",
    "uw_greeks_df",
    "uw_volatility_df",
    "uw_shorts_df",
    "uw_insider_flow_df",
    "sec_8k_df",
    "sec_13d_df",
    "price_targets_df",
    "financial_scores_df",
]
frames_t = frames
for nm in frame_names:
    assert re.search(rf"(^|\n) *{nm} =", frames_t), f"frame {nm} not assigned in slice"

# The body is kept 100% VERBATIM except two safe global renames:
#   dt -> as_of (loop var; verified no .dt / identifier collisions)
#   self._summarize_insider -> _summarize_insider (module-level alias)
# Shared-context + per-ticker frames are NOT regex-renamed (that corrupts kwarg
# names like `fundamentals=`); instead build_feature_row unpacks them into the
# exact local names the verbatim body expects (see UNPACK below).
assert ".dt." not in body and not re.search(r"[A-Za-z0-9_]dt|dt[A-Za-z0-9_]", body), "dt collision"
body_t = re.sub(r"\bdt\b", "as_of", body)
body_t = body_t.replace("self._summarize_insider", "_summarize_insider")
shared = [
    "fred_macro",
    "regime_provider",
    "spy_prices",
    "sector_etf_dict",
    "altdata_bundle",
    "finnhub_earnings_by_ticker",
    "fmp_dividends_by_ticker",
    "fmp_splits_by_ticker",
    "uw_etf_passive_by_ticker",
    "uw_market_tide_df",
    "ticker_peers",
    "ticker_rets_1m",
    "ticker_rets_3m",
    "ticker_pe",
]
# UNPACK block: bind ctx[...] / frames[...] to the local names the body uses.
unpack_lines = [f"{nm} = ctx[{nm!r}]" for nm in shared]
unpack_lines += [f"{nm} = frames[{nm!r}]" for nm in frame_names]
unpack = "\n".join(unpack_lines)
n_cont = len(re.findall(r"\n {4}continue\b", body_t))
assert n_cont == 1, f"expected 1 extract-failure continue, found {n_cont}"
body_t = re.sub(r"\n {4}continue\b", "\n    return None", body_t)
assert body_t.rstrip().endswith("pass  # GKX features are optional; extractor features suffice")
assert "self." not in body_t, "body still has self."

frame_return = "\n".join(f"        {nm!r}: {nm}," for nm in frame_names)

MODULE = (
    '"""Shared point-in-time equity feature assembly (E1-OP-4).\n'
    "\n"
    "Extracted VERBATIM from ``EquitiesModelTrainer._build_feature_matrix`` so the\n"
    "offline scorer (``ValueScorer``, used by the tournament/soak via\n"
    "``score_round_for_challenger``) builds the SAME ~38-source feature vector the\n"
    "model was trained on -- instead of a 3-kwarg subset that left ~60% of features\n"
    "NaN-imputed and collapsed walk-forward Rank IC (E1-OP-4 / PR scope).\n"
    "\n"
    "The trainer calls these too, so 'trainer matrix unchanged' is provable by a\n"
    "byte-identical golden test (scripts/_e4_golden_baseline.py). One copy of the\n"
    "assembly means trainer and scorer cannot drift apart.\n"
    "\n"
    "GENERATED by scripts/_e4_gen_assembly.py from trainer.py -- do not hand-edit;\n"
    "re-run the generator if the trainer assembly changes.\n"
    '"""\n'
    "from __future__ import annotations\n"
    "\n"
    "import logging\n"
    "from pathlib import Path\n"
    "from typing import Any\n"
    "\n"
    "import numpy as np\n"
    "import pandas as pd\n"
    "\n"
    "from sibyl.domains.equities.data.congressional_fetcher import CongressionalFetcher\n"
    "from sibyl.domains.equities.data.institutional_fetcher import InstitutionalFetcher\n"
    "from sibyl.domains.equities.data.news_fetcher import EquityNewsFetcher\n"
    "from sibyl.domains.equities.data.options_flow_fetcher import OptionsFlowFetcher\n"
    "from sibyl.domains.equities.data.short_interest_fetcher import ShortInterestFetcher\n"
    "from sibyl.domains.equities.trainer import _pit_utc_ts\n"
    "from sibyl.domains.equities.trainer import EquitiesModelTrainer as _Trainer\n"
    "\n"
    "logger = logging.getLogger(__name__)\n"
    "_summarize_insider = _Trainer._summarize_insider\n"
    "\n"
    "\n"
    "def build_shared_context(store: Any, config: Any) -> dict[str, Any]:\n"
    '    """Once-per-run setup shared across all (ticker, date) feature rows."""\n'
    + indent(setup_t, 4)
    + "\n"
    "\n"
    "    return {\n"
    '        "config": config,\n'
    '        "uw_market_tide_df": uw_market_tide_df,\n'
    '        "finnhub_earnings_by_ticker": finnhub_earnings_by_ticker,\n'
    '        "fmp_dividends_by_ticker": fmp_dividends_by_ticker,\n'
    '        "fmp_splits_by_ticker": fmp_splits_by_ticker,\n'
    '        "uw_etf_passive_by_ticker": uw_etf_passive_by_ticker,\n'
    '        "altdata_bundle": altdata_bundle,\n'
    '        "fred_macro": fred_macro,\n'
    '        "regime_provider": regime_provider,\n'
    '        "spy_prices": spy_prices,\n'
    '        "sector_etf_dict": sector_etf_dict,\n'
    '        "ticker_peers": {},\n'
    '        "ticker_rets_1m": {},\n'
    '        "ticker_rets_3m": {},\n'
    '        "ticker_pe": {},\n'
    "    }\n"
    "\n"
    "\n"
    "def build_peer_context(store: Any, tickers: list[str]) -> dict[str, Any]:\n"
    '    """Cross-ticker peer momentum/PE context (verbatim from the trainer\n'
    '    pre-calc loop). Merge the result into the shared context dict."""\n'
    "    ticker_rets_1m: dict[str, Any] = {}\n"
    "    ticker_rets_3m: dict[str, Any] = {}\n"
    "    ticker_pe: dict[str, Any] = {}\n"
    "    ticker_peers: dict[str, Any] = {}\n" + indent(peer_loop, 4) + "\n"
    "\n"
    "    return {\n"
    '        "ticker_peers": ticker_peers,\n'
    '        "ticker_rets_1m": ticker_rets_1m,\n'
    '        "ticker_rets_3m": ticker_rets_3m,\n'
    '        "ticker_pe": ticker_pe,\n'
    "    }\n"
    "\n"
    "\n"
    "def load_ticker_frames(store: Any, ticker: str) -> dict[str, Any]:\n"
    '    """Load all per-ticker source frames (PIT-sliced in build_feature_row)."""\n'
    + indent(frames_t, 4)
    + "\n"
    "\n"
    "    return {\n" + frame_return + "\n"
    "    }\n"
    "\n"
    "\n"
    "def build_feature_row(\n"
    "    store: Any,\n"
    "    ctx: dict[str, Any],\n"
    "    frames: dict[str, Any],\n"
    "    ticker: str,\n"
    "    as_of: Any,\n"
    "    *,\n"
    "    extractor: Any,\n"
    "    prices: pd.DataFrame,\n"
    ") -> dict[str, Any] | None:\n"
    '    """Full point-in-time feature dict for one (ticker, as_of), or None."""\n'
    + indent(unpack, 4)
    + "\n"
    + indent(body_t, 4)
    + "\n"
    "\n"
    "    # extractor.extract() is typed Any; the body always rebinds `features`\n"
    "    # to a dict (or returns None earlier), so this satisfies the annotation.\n"
    "    return dict(features)\n"
)

open(OUT, "w").write(MODULE)
print(f"GEN wrote {OUT} ({MODULE.count(chr(10))} lines)")
print("GEN frame_names", len(frame_names), "shared", len(shared))
