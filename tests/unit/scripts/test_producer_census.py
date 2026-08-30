"""A domain-gated producer with a domain-agnostic consumer is dead on arrival.

Five times now a consumer has shipped against shared state whose only writers
were scoped to a different domain. The most recent (PR #2014, 2026-08-30): the
weather observation recorder read `PaperMarketClient.quote_quality`, which is
populated only by `update_quote` — whose three call sites are all crypto-scoped.
Zero rows would ever have been written. Eighteen tests passed, because every one
of them injected the producer's state directly.

Review does not catch this: review reads the consumer, and the consumer is
correct. Tests do not catch it: a test that injects the collaborator proves the
function works GIVEN the collaborator, and says nothing about whether production
can supply one. What catches it is asking, mechanically, "who writes this, and is
that writer reachable for MY domain?"
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts"))

from producer_census import (  # noqa: E402
    CensusEntry,
    call_site_domains,
    check_entry,
    load_registry,
)


def _parsed(src: str) -> dict:
    return {"m.py": ast.parse(src)}


class TestCallSiteScope:
    """What restricts a call site to a domain, and what does not."""

    def test_an_import_from_a_domain_package_scopes_the_call(self):
        """The factory.py:1957 shape — the call's data comes from one domain."""
        trees = _parsed(
            "def seed(client, cid):\n"
            "    from sibyl.domains.crypto.bracket_scan import get_scanned_market\n"
            "    m = get_scanned_market(cid)\n"
            "    client.update_quote(cid, m['bid'], m['ask'])\n"
        )
        sites = call_site_domains(trees, "update_quote")
        assert [s.domains for s in sites] == [{"crypto"}]

    def test_an_if_guard_naming_a_domain_scopes_the_call(self):
        trees = _parsed(
            "def run(client, cid, domain_names):\n"
            "    if 'crypto' in domain_names:\n"
            "        client.update_quote(cid, 1, 2)\n"
        )
        assert [s.domains for s in call_site_domains(trees, "update_quote")] == [{"crypto"}]

    def test_a_guard_the_call_is_NOT_inside_does_not_scope_it(self):
        """Control flow, not proximity. A domain mentioned in a sibling branch
        says nothing about this call."""
        trees = _parsed(
            "def run(client, cid, domain_names):\n"
            "    if 'crypto' in domain_names:\n"
            "        pass\n"
            "    client.update_quote(cid, 1, 2)\n"
        )
        assert [s.domains for s in call_site_domains(trees, "update_quote")] == [set()]

    def test_a_domain_named_elsewhere_in_the_function_does_not_scope_the_call(self):
        """The first cut of this check unioned every enclosing scope, so one
        mention of a domain anywhere in a long function marked the call as
        serving it — and a call site that serves EVERYTHING passes the census
        vacuously. Precision here is what keeps the check non-vacuous."""
        trees = _parsed(
            "def run(client, cid):\n"
            "    label = 'weather'\n"
            "    other = 'nfl'\n"
            "    client.update_quote(cid, 1, 2)\n"
        )
        assert [s.domains for s in call_site_domains(trees, "update_quote")] == [set()]

    def test_a_method_is_scoped_by_where_its_CLASS_is_constructed(self):
        """The quote_feed.py:246 shape — the method body is domain-agnostic and
        the gate is at the construction site, a scope away."""
        trees = {
            "feed.py": ast.parse(
                "class Feed:\n"
                "    def sweep(self, client, cid):\n"
                "        client.update_quote(cid, 1, 2)\n"
            ),
            "factory.py": ast.parse(
                "def build(domain_names):\n"
                "    if 'crypto' in domain_names:\n"
                "        return Feed()\n"
            ),
        }
        assert [s.domains for s in call_site_domains(trees, "update_quote")] == [{"crypto"}]

    def test_one_unguarded_construction_makes_the_method_unscoped(self):
        """If ANY construction is unguarded the class can serve any domain, so
        the honest answer is 'unscoped' — not the union of the guarded ones."""
        trees = {
            "feed.py": ast.parse(
                "class Feed:\n"
                "    def sweep(self, client, cid):\n"
                "        client.update_quote(cid, 1, 2)\n"
            ),
            "a.py": ast.parse(
                "def build(domain_names):\n"
                "    if 'crypto' in domain_names:\n"
                "        return Feed()\n"
            ),
            "b.py": ast.parse("def build_any():\n    return Feed()\n"),
        }
        assert [s.domains for s in call_site_domains(trees, "update_quote")] == [set()]


class TestCheck:
    def _entry(self, **kw):
        base = dict(
            name="paper_client.quote_quality",
            producer="update_quote",
            domains={"crypto", "weather"},
            consumers=["the weather observation recorder"],
        )
        base.update(kw)
        return CensusEntry(**base)

    def test_a_domain_no_call_site_serves_is_reported(self):
        """The #2014 defect, in miniature."""
        trees = _parsed(
            "def seed(client, cid):\n"
            "    from sibyl.domains.crypto.bracket_scan import get_scanned_market\n"
            "    client.update_quote(cid, 1, 2)\n"
        )
        v = check_entry(self._entry(), trees)
        assert not v.ok
        assert v.uncovered == {"weather"}
        assert "weather" in v.message

    def test_an_unscoped_call_site_covers_every_declared_domain(self):
        """A call site with no visible domain restriction genuinely can serve
        any domain; claiming otherwise would make the check cry wolf."""
        trees = _parsed("def seed(client, cid):\n    client.update_quote(cid, 1, 2)\n")
        assert check_entry(self._entry(), trees).ok

    def test_a_producer_with_NO_call_sites_fails_loudly(self):
        """The degenerate case of the same defect: nothing writes this at all.
        Vacuous-truth over an empty set would report PASS."""
        trees = _parsed("def unrelated():\n    pass\n")
        v = check_entry(self._entry(), trees)
        assert not v.ok
        assert "no call sites" in v.message.lower()

    def test_full_coverage_passes(self):
        trees = {
            "c.py": ast.parse(
                "def a(client, cid):\n"
                "    from sibyl.domains.crypto.bracket_scan import x\n"
                "    client.update_quote(cid, 1, 2)\n"
            ),
            "w.py": ast.parse(
                "def b(client, cid):\n"
                "    from sibyl.domains.weather.market_scanner import y\n"
                "    client.update_quote(cid, 1, 2)\n"
            ),
        }
        assert check_entry(self._entry(), trees).ok


class TestRegistry:
    def test_the_registry_parses_and_declares_at_least_one_producer(self):
        entries = load_registry()
        assert entries, "an empty registry makes this check vacuous"
        for e in entries:
            assert e.producer and e.domains and e.consumers

    @pytest.mark.parametrize("field", ["producer", "domains", "consumers"])
    def test_every_entry_declares_the_load_bearing_fields(self, field):
        for e in load_registry():
            assert getattr(e, field), f"{e.name} is missing {field}"
