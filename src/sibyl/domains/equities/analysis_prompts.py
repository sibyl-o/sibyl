"""Versioned prompt templates for Claude equity analysis.

Separate file so prompts can be iterated without changing logic.
Each prompt requests strict JSON output with explicit field names and ranges.
"""

from __future__ import annotations

PROMPT_VERSION = "1.0"

# ---------------------------------------------------------------------------
# Signal field specifications (shared across all prompts)
# ---------------------------------------------------------------------------

_FILING_FIELDS = """\
- "management_quality": float 0.0-1.0 (0=poor, 1=excellent; assess tone, \
clarity of strategy, capital allocation track record)
- "moat_durability": float 0.0-1.0 (0=no moat, 1=wide moat; consider \
network effects, switching costs, intangible assets, cost advantages, \
efficient scale)
- "revenue_quality": float 0.0-1.0 (0=lumpy/one-time, 1=highly recurring; \
assess subscription mix, contract visibility, customer concentration)
- "growth_trajectory": float 0.0-1.0 (0=declining, 0.5=stable, 1=strong \
growth; based on revenue trends, TAM expansion, new products)
- "risk_severity": float 0.0-1.0 (0=minimal risk, 1=severe risk; evaluate \
litigation, leverage, customer concentration, regulatory exposure)
- "accounting_red_flags": float 0.0-1.0 (0=clean, 1=major concerns; look \
for aggressive revenue recognition, unusual accruals, related-party \
transactions, auditor changes)
- "forward_guidance_confidence": float 0.0-1.0 (0=vague/absent, \
1=specific and credible; assess specificity of guidance and management \
track record of meeting prior guidance)
- "lead_time_weeks": integer 0-104 (longest *binding* lead-time on \
inputs in the CapEx note or risk factors — e.g. "12-month commitment \
for HBM3e" → 52, "supplier agreement of 6 weeks" → 6. 0 if no binding \
lead-time disclosed. Cap at 104. Be conservative: only count contractually \
or capacity-bound commitments, not aspirational guidance)"""

_NEWS_FIELDS = """\
- "competitive_position_delta": float -1.0 to 1.0 (-1=major competitive \
threat, 0=neutral, 1=major competitive gain; new competitors, market share \
shifts, product launches vs peers)
- "catalyst_present": boolean (true if a specific identifiable catalyst \
exists within the next 6 months)
- "catalyst_type": one of "product_launch", "M_and_A", "restructuring", \
"regulatory", "earnings", "other" (only relevant if catalyst_present is true)
- "sector_tailwind": float 0.0-1.0 (0=strong headwind, 0.5=neutral, \
1=strong tailwind; macro trends, industry cycle, regulatory changes)
- "valuation_attractiveness": float 0.0-1.0 (0=extremely overvalued, \
0.5=fair, 1=extremely undervalued; relative to growth and sector peers)"""

_COMPOSITE_FIELDS = """\
- "overall_conviction": float 0.0-1.0 (0=strong sell, 0.5=neutral, \
1=strong buy; synthesize all filing and news signals into a single score)
- "reasoning": string, 2-3 sentences explaining the conviction score"""

# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

EQUITY_ANALYSIS_SYSTEM_PROMPT = (
    "You are a senior equity research analyst with deep expertise in "
    "fundamental analysis, financial statement analysis, and competitive "
    "strategy. You analyze SEC filings and news to produce structured, "
    "quantitative investment signals. You are precise, skeptical of "
    "management spin, and alert to accounting irregularities. "
    "Always respond with ONLY valid JSON. No markdown, no code fences, "
    "no commentary outside the JSON object."
)

# ---------------------------------------------------------------------------
# Filing analysis prompt (10-K / 10-Q)
# ---------------------------------------------------------------------------

_FILING_TEMPLATE = """\
Analyze the following {filing_type} filing section for {ticker} ({company_name}).

Filing text:
{filing_text}

Produce a JSON object with these fields:
{filing_fields}

Respond with ONLY valid JSON. No markdown, no code fences.\
"""

FILING_ANALYSIS_PROMPT = _FILING_TEMPLATE.replace("{filing_fields}", _FILING_FIELDS)

# ---------------------------------------------------------------------------
# News analysis prompt
# ---------------------------------------------------------------------------

_NEWS_TEMPLATE = """\
Analyze the following recent news about {ticker} ({company_name}).

News:
{news_text}

Produce a JSON object with these fields:
{news_fields}

Respond with ONLY valid JSON. No markdown, no code fences.\
"""

NEWS_ANALYSIS_PROMPT = _NEWS_TEMPLATE.replace("{news_fields}", _NEWS_FIELDS)

# ---------------------------------------------------------------------------
# Composite prompt (filing + news -> overall conviction)
# ---------------------------------------------------------------------------

_COMPOSITE_TEMPLATE = """\
You are synthesizing a final investment signal for {ticker}.

Filing analysis (structured JSON from 10-K/10-Q review):
{filing_analysis_json}

News analysis (structured JSON from recent news review):
{news_analysis_json}

Fundamentals summary:
{fundamentals_summary}

Produce a single JSON object that includes ALL of the following fields:

Filing signals:
{filing_fields}

News signals:
{news_fields}

Composite signal:
{composite_fields}

You may adjust the filing and news signal values based on the full picture. \
The overall_conviction should reflect your holistic assessment.

Respond with ONLY valid JSON. No markdown, no code fences.\
"""

COMPOSITE_PROMPT = (
    _COMPOSITE_TEMPLATE.replace("{filing_fields}", _FILING_FIELDS)
    .replace("{news_fields}", _NEWS_FIELDS)
    .replace("{composite_fields}", _COMPOSITE_FIELDS)
)


# ---------------------------------------------------------------------------
# Injectable prompt view (for the optimizer)
# ---------------------------------------------------------------------------

from dataclasses import dataclass  # noqa: E402 — kept near its sole use


@dataclass(frozen=True)
class AnalysisPrompts:
    """An overridable bundle of the analyst's optimizable prompt text.

    Holds the four optimizable values (system prompt + the three field-spec
    blocks) and recomposes the runtime prompts from the raw templates. The
    optimizer passes a mutated instance to :class:`ClaudeEquityAnalyst`; production
    uses :data:`DEFAULT_ANALYSIS_PROMPTS`, which is byte-identical to the module
    constants — so this adds an injection seam with zero behavior change.
    """

    system: str
    filing_fields: str
    news_fields: str
    composite_fields: str

    @property
    def filing_prompt(self) -> str:
        return _FILING_TEMPLATE.replace("{filing_fields}", self.filing_fields)

    @property
    def news_prompt(self) -> str:
        return _NEWS_TEMPLATE.replace("{news_fields}", self.news_fields)

    @property
    def composite_prompt(self) -> str:
        return (
            _COMPOSITE_TEMPLATE.replace("{filing_fields}", self.filing_fields)
            .replace("{news_fields}", self.news_fields)
            .replace("{composite_fields}", self.composite_fields)
        )


DEFAULT_ANALYSIS_PROMPTS = AnalysisPrompts(
    system=EQUITY_ANALYSIS_SYSTEM_PROMPT,
    filing_fields=_FILING_FIELDS,
    news_fields=_NEWS_FIELDS,
    composite_fields=_COMPOSITE_FIELDS,
)
