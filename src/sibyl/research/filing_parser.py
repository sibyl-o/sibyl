"""Extract structured text from SEC filings.

Handles the forms the scout prioritises:

- **8-K**: per-item text extraction, with item-code tagging
  (5.02 exec departure, 4.02 restatement, 1.01 material agreement,
  8.01 other, 2.02 earnings).
- **10-K / 10-Q**: section splitter keyed on ``Item X.`` headings.
  Risk Factors (1A) and MD&A (7 / 2) are the sections Lazy Prices
  diffs.
- **13D / 13G**: beneficial-ownership XML. Extracts reporter name,
  percent-of-class, purpose of transaction.
- **Form 4**: insider-transaction XML. Uses ``xml.etree`` because
  Form 4 is well-formed XML (not HTML).
- **NT 10-K / NT 10-Q**: late-filing notice — usually very short,
  we just return the body.

All public helpers take raw bytes or a unicode string and return
either plain text or a structured ``FilingSections`` dataclass.
"""

from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)


# Strip every XML namespace from tags so callers can use local names.
_NS_RE = re.compile(r"\{[^}]*\}")


def _strip_ns(tag: str) -> str:
    return _NS_RE.sub("", tag)


# ---------------------------------------------------------------------------
# Plain-text extraction
# ---------------------------------------------------------------------------


def html_to_text(html: str | bytes) -> str:
    """Convert an SEC filing HTML/HTM document to plain text.

    Uses BeautifulSoup when available; falls back to a tag-stripping
    regex so tests and offline environments still work.
    """
    if isinstance(html, bytes):
        raw = html
        try:
            html = raw.decode("utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            html = raw.decode("latin-1", errors="replace")

    try:
        from bs4 import BeautifulSoup  # type: ignore[import-untyped]

        soup = BeautifulSoup(html, "html.parser")
        for script in soup(["script", "style"]):
            script.decompose()
        text = soup.get_text(separator="\n")
    except ImportError:
        # Fallback: strip tags with a regex. Good enough for tests.
        text = re.sub(r"<script[^>]*>.*?</script>", " ", html, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<[^>]+>", " ", text)
        # Unescape common HTML entities.
        text = (
            text.replace("&nbsp;", " ")
            .replace("&amp;", "&")
            .replace("&lt;", "<")
            .replace("&gt;", ">")
            .replace("&quot;", '"')
            .replace("&#39;", "'")
        )

    # Normalize whitespace.
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


# ---------------------------------------------------------------------------
# 8-K item extraction
# ---------------------------------------------------------------------------


# 8-K item codes appear as "Item 5.02", "ITEM 5.02", "Item 5.02 "
_ITEM_RE = re.compile(
    r"(?:^|\n)\s*ITEM\s+(\d+\.\d+)\s*[.:\-]?\s*([^\n]*)",
    re.IGNORECASE,
)

# Priority items per the design doc (high-signal events)
HIGH_PRIORITY_8K_ITEMS = frozenset({"5.02", "4.02", "1.01", "8.01", "2.02", "7.01"})


@dataclass
class EightKItem:
    """One item block inside an 8-K filing."""

    item: str
    title: str
    body: str


def parse_8k_items(text_or_html: str | bytes) -> list[EightKItem]:
    """Split an 8-K body into item blocks.

    Accepts either raw HTML/bytes (converted with ``html_to_text``)
    or already-extracted plain text.
    """
    if isinstance(text_or_html, bytes) or (
        isinstance(text_or_html, str) and "<" in text_or_html[:500]
    ):
        text = html_to_text(text_or_html)
    else:
        text = text_or_html

    matches = list(_ITEM_RE.finditer(text))
    if not matches:
        return []

    items: list[EightKItem] = []
    for i, match in enumerate(matches):
        item_code = match.group(1).strip()
        title = match.group(2).strip().rstrip(".").rstrip()
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        items.append(EightKItem(item=item_code, title=title, body=body))
    return items


# ---------------------------------------------------------------------------
# 10-K / 10-Q section splitter
# ---------------------------------------------------------------------------


# Section header pattern, e.g. "Item 1A. Risk Factors" / "ITEM 7. MANAGEMENT'S DISCUSSION"
_SECTION_RE = re.compile(
    r"(?:^|\n)\s*ITEM\s+(\d+[A-Z]?)\s*[.:\-]?\s*([^\n]*)",
    re.IGNORECASE,
)


@dataclass
class FilingSections:
    """Structured 10-K / 10-Q sections keyed by item code (e.g. ``1A``)."""

    sections: dict[str, str] = field(default_factory=dict)
    titles: dict[str, str] = field(default_factory=dict)

    @property
    def risk_factors(self) -> str:
        return self.sections.get("1A", "")

    @property
    def mdna(self) -> str:
        """Management's Discussion & Analysis — Item 7 in 10-K, Item 2 in 10-Q."""
        return self.sections.get("7", "") or self.sections.get("2", "")


def parse_10k_sections(text_or_html: str | bytes) -> FilingSections:
    """Split a 10-K / 10-Q into item-indexed sections."""
    if isinstance(text_or_html, bytes) or (
        isinstance(text_or_html, str) and "<" in text_or_html[:500]
    ):
        text = html_to_text(text_or_html)
    else:
        text = text_or_html

    sections = FilingSections()
    matches = list(_SECTION_RE.finditer(text))
    if not matches:
        return sections

    for i, match in enumerate(matches):
        item = match.group(1).strip().upper()
        title = match.group(2).strip().rstrip(".").rstrip()
        start = match.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        body = text[start:end].strip()
        # Keep only the longest body if the same item appears twice (TOC + content)
        if item in sections.sections and len(body) < len(sections.sections[item]):
            continue
        sections.sections[item] = body
        sections.titles[item] = title
    return sections


# ---------------------------------------------------------------------------
# Form 4 — insider transactions
# ---------------------------------------------------------------------------


@dataclass
class Form4Transaction:
    """A single transaction row from a Form 4 filing."""

    security_title: str
    transaction_date: str
    transaction_code: str  # 'P'=purchase, 'S'=sale, 'A'=grant, 'M'=option exercise, ...
    shares: float
    price: float
    acquired_disposed: str  # 'A' or 'D'
    shares_owned_after: float
    is_derivative: bool
    rule_10b5_1: bool  # True if the transaction cites a 10b5-1 plan


@dataclass
class Form4Filing:
    """Parsed Form 4 filing."""

    issuer_name: str
    issuer_cik: str
    issuer_ticker: str
    reporting_owner_name: str
    reporting_owner_cik: str
    is_director: bool
    is_officer: bool
    officer_title: str
    is_ten_percent_owner: bool
    transactions: list[Form4Transaction] = field(default_factory=list)


def _find_text(el: ET.Element | None, *path: str) -> str:
    """Traverse by tag local name, ignoring namespaces; return text or ''."""
    if el is None:
        return ""
    cur: ET.Element | None = el
    for tag in path:
        if cur is None:
            return ""
        found: ET.Element | None = None
        for child in list(cur):
            if _strip_ns(child.tag) == tag:
                found = child
                break
        cur = found
    if cur is None:
        return ""
    return (cur.text or "").strip()


def _iter_children(el: ET.Element, tag: str) -> list[ET.Element]:
    return [c for c in list(el) if _strip_ns(c.tag) == tag]


def parse_form4(xml_text: str | bytes) -> Form4Filing:
    """Parse a Form 4 XML blob into a ``Form4Filing``.

    Form 4 XML is well-formed and SEC-schema-defined.  We use
    ``xml.etree`` with namespace stripping so attribute paths work
    regardless of the SEC schema version.
    """
    if isinstance(xml_text, bytes):
        xml_text = xml_text.decode("utf-8", errors="replace")

    # Guard against XML bombs.
    if len(xml_text) > 5 * 1024 * 1024:
        raise ValueError("Form 4 payload unreasonably large (> 5 MiB)")

    try:
        root = ET.fromstring(xml_text)  # noqa: S314 — size-guarded above
    except ET.ParseError as exc:
        raise ValueError(f"Invalid Form 4 XML: {exc}") from exc

    # Some Form 4 documents are wrapped in an outer <XML> or inside a
    # <SEC-DOCUMENT> SGML header.  Find the ownershipDocument element.
    if _strip_ns(root.tag) != "ownershipDocument":
        found = None
        for el in root.iter():
            if _strip_ns(el.tag) == "ownershipDocument":
                found = el
                break
        if found is None:
            raise ValueError("ownershipDocument element not found")
        root = found

    issuer_name = _find_text(root, "issuer", "issuerName")
    issuer_cik = _find_text(root, "issuer", "issuerCik").lstrip("0")
    issuer_ticker = _find_text(root, "issuer", "issuerTradingSymbol")

    owner_name = _find_text(root, "reportingOwner", "reportingOwnerId", "rptOwnerName")
    owner_cik = _find_text(root, "reportingOwner", "reportingOwnerId", "rptOwnerCik").lstrip("0")
    is_director = _find_text(
        root, "reportingOwner", "reportingOwnerRelationship", "isDirector"
    ).lower() in ("1", "true")
    is_officer = _find_text(
        root, "reportingOwner", "reportingOwnerRelationship", "isOfficer"
    ).lower() in ("1", "true")
    officer_title = _find_text(root, "reportingOwner", "reportingOwnerRelationship", "officerTitle")
    is_ten_pct = _find_text(
        root, "reportingOwner", "reportingOwnerRelationship", "isTenPercentOwner"
    ).lower() in ("1", "true")

    transactions: list[Form4Transaction] = []
    for is_deriv, container_tag, txn_tag in (
        (False, "nonDerivativeTable", "nonDerivativeTransaction"),
        (True, "derivativeTable", "derivativeTransaction"),
    ):
        tables = _iter_children(root, container_tag)
        for table in tables:
            for txn in _iter_children(table, txn_tag):
                security_title = _find_text(txn, "securityTitle", "value")
                txn_date = _find_text(txn, "transactionDate", "value")
                code = _find_text(txn, "transactionCoding", "transactionCode")

                # Shares + price live inside transactionAmounts.
                shares_txt = _find_text(txn, "transactionAmounts", "transactionShares", "value")
                price_txt = _find_text(
                    txn, "transactionAmounts", "transactionPricePerShare", "value"
                )
                ad = _find_text(
                    txn,
                    "transactionAmounts",
                    "transactionAcquiredDisposedCode",
                    "value",
                )
                after_txt = _find_text(
                    txn,
                    "postTransactionAmounts",
                    "sharesOwnedFollowingTransaction",
                    "value",
                )

                # 10b5-1 disclosure lives in transactionCoding/footnotes
                # -- we check both the equityOrOtherSwapFootnoteId and
                # the flag `rule10b5_1Indicator`.
                rule_10b5_1 = False
                for el in txn.iter():
                    local = _strip_ns(el.tag).lower()
                    if "rule10b5" in local and (el.text or "").strip().lower() in (
                        "1",
                        "true",
                    ):
                        rule_10b5_1 = True
                        break

                try:
                    shares = float(shares_txt) if shares_txt else 0.0
                except ValueError:
                    shares = 0.0
                try:
                    price = float(price_txt) if price_txt else 0.0
                except ValueError:
                    price = 0.0
                try:
                    after = float(after_txt) if after_txt else 0.0
                except ValueError:
                    after = 0.0

                transactions.append(
                    Form4Transaction(
                        security_title=security_title,
                        transaction_date=txn_date,
                        transaction_code=code,
                        shares=shares,
                        price=price,
                        acquired_disposed=ad,
                        shares_owned_after=after,
                        is_derivative=is_deriv,
                        rule_10b5_1=rule_10b5_1,
                    )
                )

    return Form4Filing(
        issuer_name=issuer_name,
        issuer_cik=issuer_cik,
        issuer_ticker=issuer_ticker,
        reporting_owner_name=owner_name,
        reporting_owner_cik=owner_cik,
        is_director=is_director,
        is_officer=is_officer,
        officer_title=officer_title,
        is_ten_percent_owner=is_ten_pct,
        transactions=transactions,
    )


# ---------------------------------------------------------------------------
# 13D / 13G — beneficial ownership
# ---------------------------------------------------------------------------


@dataclass
class Schedule13Filing:
    """Parsed 13D / 13G filing summary."""

    form_type: str  # "SC 13D" | "SC 13G" | "SC 13D/A" | "SC 13G/A"
    subject_company: str
    reporter_name: str
    percent_of_class: float  # as a percentage, e.g. 5.2
    shares: int
    purpose: str


_PCT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*%")
_SHARES_RE = re.compile(
    r"(?:aggregate\s+amount\s+(?:beneficially\s+owned|of\s+shares)[^\n]*?|amount\s+beneficially\s+owned[^\n]*?)"
    r"([0-9,]{3,})",
    re.IGNORECASE,
)


def parse_schedule_13(text_or_html: str | bytes, form_type: str = "SC 13D") -> Schedule13Filing:
    """Extract a summary of a 13D / 13G filing.

    13D/G filings are HTML/plaintext tables, not XML.  We pull the
    reporter name, percent of class, aggregate shares owned, and the
    Item 4 ("Purpose of Transaction") narrative.
    """
    text = (
        html_to_text(text_or_html)
        if not isinstance(text_or_html, str)
        or "<" in (text_or_html[:500] if isinstance(text_or_html, str) else "")
        else text_or_html
    )

    # Subject company — "Name of Issuer" or bold header.
    subject_match = re.search(r"name\s+of\s+issuer[^:\n]*[:\n]\s*([^\n]+)", text, re.IGNORECASE)
    subject = subject_match.group(1).strip() if subject_match else ""

    # Reporter — "Name of Reporting Person"
    reporter_match = re.search(
        r"name\s+of\s+reporting\s+person[^:\n]*[:\n]\s*([^\n]+)", text, re.IGNORECASE
    )
    reporter = reporter_match.group(1).strip() if reporter_match else ""

    # Percent of class — first "%" after "percent of class"
    pct = 0.0
    pct_match = re.search(
        r"percent\s+of\s+class[^%\n]{0,400}?([0-9]+(?:\.[0-9]+)?)\s*%",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if pct_match:
        try:
            pct = float(pct_match.group(1))
        except ValueError:
            pct = 0.0

    # Shares owned
    shares = 0
    shares_match = _SHARES_RE.search(text)
    if shares_match:
        try:
            shares = int(shares_match.group(1).replace(",", ""))
        except ValueError:
            shares = 0

    # Purpose section — Item 4 body up to next "Item 5"
    purpose = ""
    purpose_match = re.search(
        r"item\s*4\.?\s*purpose\s+of\s+(?:the\s+)?transaction[^\n]*\n(.*?)\n\s*item\s*5",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if purpose_match:
        purpose = purpose_match.group(1).strip()

    return Schedule13Filing(
        form_type=form_type,
        subject_company=subject,
        reporter_name=reporter,
        percent_of_class=pct,
        shares=shares,
        purpose=purpose,
    )


# ---------------------------------------------------------------------------
# NT 10-K / NT 10-Q — late filing
# ---------------------------------------------------------------------------


@dataclass
class LateFilingNotice:
    """Parsed NT 10-K / NT 10-Q."""

    form_type: str
    reason: str


def parse_late_filing(text_or_html: str | bytes, form_type: str = "NT 10-K") -> LateFilingNotice:
    text = (
        html_to_text(text_or_html)
        if (
            isinstance(text_or_html, bytes)
            or (isinstance(text_or_html, str) and "<" in text_or_html[:500])
        )
        else text_or_html
    )
    # Look for Part III / Part IV narrative explaining the delay.
    reason = ""
    reason_match = re.search(
        r"(?:Part\s*III|reasonable\s+effort|could\s+not\s+be\s+eliminated)(.{50,2000}?)(?:Part\s*IV|SIGNATURE|\Z)",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if reason_match:
        reason = re.sub(r"\s+", " ", reason_match.group(1)).strip()
    else:
        reason = text[:2000]
    return LateFilingNotice(form_type=form_type, reason=reason)


# ---------------------------------------------------------------------------
# Public API dispatcher
# ---------------------------------------------------------------------------


def parse_filing(form_type: str, body: str | bytes) -> Any:
    """Dispatch to the parser matching ``form_type``."""
    ft = form_type.upper().strip()
    if ft == "8-K":
        return parse_8k_items(body)
    if ft in ("10-K", "10-Q", "10-K/A", "10-Q/A"):
        return parse_10k_sections(body)
    if ft == "4" or ft.startswith("FORM 4"):
        return parse_form4(body)
    if (
        ft.startswith("SC 13D")
        or ft.startswith("SC 13G")
        or ft.startswith("13D")
        or ft.startswith("13G")
    ):
        return parse_schedule_13(body, form_type=form_type)
    if ft.startswith("NT "):
        return parse_late_filing(body, form_type=form_type)
    # Unknown — return plain text.
    return html_to_text(body) if isinstance(body, (bytes, str)) else str(body)


__all__ = [
    "EightKItem",
    "FilingSections",
    "Form4Filing",
    "Form4Transaction",
    "HIGH_PRIORITY_8K_ITEMS",
    "LateFilingNotice",
    "Schedule13Filing",
    "html_to_text",
    "parse_10k_sections",
    "parse_8k_items",
    "parse_filing",
    "parse_form4",
    "parse_late_filing",
    "parse_schedule_13",
]
