"""LLM-powered contract description parser.

Parses contract descriptions to extract structured metadata:
underlying asset, contract type, settlement conditions, key dates,
and domain routing hints.

Uses Claude (Haiku for cost efficiency) with long-TTL caching
since contract descriptions are static.

Falls back to keyword heuristics when Claude is unavailable.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

from sibyl.llm_budget import LLMBudgetTracker, estimate_cost

logger = logging.getLogger(__name__)

try:
    from sibyl import claude_cli as anthropic

    _HAS_ANTHROPIC = True
except ImportError:
    anthropic = None  # type: ignore[assignment]
    _HAS_ANTHROPIC = False


@dataclass(frozen=True)
class ContractMetadata:
    """Structured metadata parsed from a contract description."""

    underlying: str = ""
    contract_type: str = "binary"
    settlement_condition: str = ""
    key_dates: list[str] = field(default_factory=list)
    related_assets: list[str] = field(default_factory=list)
    domain_hint: str = ""


@dataclass
class ContractParserConfig:
    """Configuration for ClaudeContractParser."""

    api_key: str = ""
    model: str = "claude-haiku-4-5-20251001"
    max_tokens: int = 400
    temperature: float = 0.0
    enabled: bool = True


# Heuristic keyword → domain mapping
_DOMAIN_KEYWORDS: dict[str, list[str]] = {
    "crypto": [
        "bitcoin",
        "btc",
        "ethereum",
        "eth",
        "crypto",
        "defi",
        "token",
        "blockchain",
        "solana",
        "sol",
    ],
    "nfl": [
        "nfl",
        "football",
        "quarterback",
        "touchdown",
        "chiefs",
        "eagles",
        "super bowl",
        "yards",
    ],
    "mlb": [
        "mlb",
        "baseball",
        "home run",
        "pitcher",
        "batting",
        "yankees",
        "dodgers",
        "world series",
    ],
    "nhl": ["nhl", "hockey", "goal", "puck", "stanley cup", "bruins", "rangers"],
    "weather": [
        "temperature",
        "weather",
        "rain",
        "snow",
        "degrees",
        "fahrenheit",
        "celsius",
        "precipitation",
        "wind",
    ],
    "economics": [
        "gdp",
        "inflation",
        "cpi",
        "fed",
        "interest rate",
        "unemployment",
        "jobs",
        "fomc",
        "treasury",
    ],
}

_ASSET_PATTERNS: list[tuple[str, str]] = [
    (r"\bbitcoin\b|\bbtc\b", "BTC"),
    (r"\bethereum\b|\beth\b", "ETH"),
    (r"\bsolana\b|\bsol\b", "SOL"),
    (r"\bdogecoin\b|\bdoge\b", "DOGE"),
    (r"\bripple\b|\bxrp\b", "XRP"),
]


class ClaudeContractParser:
    """Parse contract descriptions into structured metadata.

    Uses Claude for rich parsing with keyword heuristic fallback.
    Results are cached by contract_id (contracts don't change).
    """

    def __init__(
        self,
        config: ContractParserConfig | None = None,
        budget: LLMBudgetTracker | None = None,
    ) -> None:
        self._config = config or ContractParserConfig()
        self._budget = budget
        self._use_llm = self._config.enabled and _HAS_ANTHROPIC and bool(self._config.api_key)
        self._client = None
        if self._use_llm:
            self._client = anthropic.Anthropic(api_key=self._config.api_key)
        self._cache: dict[str, ContractMetadata] = {}

    def parse(
        self,
        description: str,
        contract_id: str,
    ) -> ContractMetadata:
        """Parse a contract description into structured metadata.

        Returns cached result if available. Falls back to keyword
        heuristics if Claude is unavailable.
        """
        if contract_id in self._cache:
            return self._cache[contract_id]

        if self._use_llm and self._client is not None:
            if not (self._budget and not self._budget.can_spend(0.005)):
                try:
                    result = self._parse_llm(description, contract_id)
                    self._cache[contract_id] = result
                    return result
                except Exception:
                    logger.warning(
                        "Claude contract parsing failed for %s, using heuristic",
                        contract_id,
                        exc_info=True,
                    )

        result = self._parse_heuristic(description, contract_id)
        self._cache[contract_id] = result
        return result

    def save_cache(self, path: str) -> None:
        """Persist cache to JSON."""
        data = {}
        for cid, meta in self._cache.items():
            data[cid] = {
                "underlying": meta.underlying,
                "contract_type": meta.contract_type,
                "settlement_condition": meta.settlement_condition,
                "key_dates": meta.key_dates,
                "related_assets": meta.related_assets,
                "domain_hint": meta.domain_hint,
            }
        Path(path).write_text(json.dumps(data, indent=2))

    def load_cache(self, path: str) -> None:
        """Load cache from JSON."""
        p = Path(path)
        if not p.exists():
            return
        data = json.loads(p.read_text())
        for cid, d in data.items():
            self._cache[cid] = ContractMetadata(
                underlying=d.get("underlying", ""),
                contract_type=d.get("contract_type", "binary"),
                settlement_condition=d.get("settlement_condition", ""),
                key_dates=d.get("key_dates", []),
                related_assets=d.get("related_assets", []),
                domain_hint=d.get("domain_hint", ""),
            )

    def _parse_llm(
        self,
        description: str,
        contract_id: str,
    ) -> ContractMetadata:
        """Parse via Claude API."""
        prompt = (
            "Parse this prediction market contract and extract structured metadata.\n\n"
            f"Contract ID: {contract_id}\n"
            f"Description: {description}\n\n"
            "Respond with ONLY valid JSON:\n"
            '{"underlying": "<primary asset or subject>", '
            '"contract_type": "<binary|range|bracket|spread>", '
            '"settlement_condition": "<human-readable condition>", '
            '"key_dates": ["<ISO 8601 dates>"], '
            '"related_assets": ["<correlated tickers>"], '
            '"domain_hint": "<crypto|nfl|mlb|nhl|weather|economics>"}'
        )
        response = self._client.messages.create(  # type: ignore[union-attr]
            model=self._config.model,
            max_tokens=self._config.max_tokens,
            temperature=self._config.temperature,
            messages=[{"role": "user", "content": prompt}],
        )
        if self._budget and hasattr(response, "usage"):
            cost = estimate_cost(
                self._config.model,
                response.usage.input_tokens,
                response.usage.output_tokens,
            )
            self._budget.record_spend(
                cost,
                module="contract_parser",
                model=self._config.model,
                tokens_in=response.usage.input_tokens,
                tokens_out=response.usage.output_tokens,
            )
        block = response.content[0]
        text = getattr(block, "text", "").strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        data = json.loads(text)
        return ContractMetadata(
            underlying=str(data.get("underlying", "")),
            contract_type=str(data.get("contract_type", "binary")),
            settlement_condition=str(data.get("settlement_condition", "")),
            key_dates=list(data.get("key_dates", [])),
            related_assets=list(data.get("related_assets", [])),
            domain_hint=str(data.get("domain_hint", "")),
        )

    def _parse_heuristic(
        self,
        description: str,
        contract_id: str,
    ) -> ContractMetadata:
        """Keyword-based fallback parsing."""
        desc_lower = description.lower()

        # Detect underlying asset
        underlying = ""
        for pattern, asset in _ASSET_PATTERNS:
            if re.search(pattern, desc_lower):
                underlying = asset
                break

        # Detect domain
        domain_hint = ""
        best_score = 0
        for domain, keywords in _DOMAIN_KEYWORDS.items():
            score = sum(1 for kw in keywords if kw in desc_lower)
            if score > best_score:
                best_score = score
                domain_hint = domain

        return ContractMetadata(
            underlying=underlying,
            contract_type="binary",
            settlement_condition=description[:200],
            domain_hint=domain_hint,
        )
