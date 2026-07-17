"""Pure settled-set hygiene guard (#1268 item 2): confidently-foreign predicate.

Safety-critical property: FAIL-OPEN. Dropping a genuinely-native settled id would
make the book forget it settled and re-settle it (double-book PnL — the exact bug
the settled set exists to prevent). So a drop (True) is returned ONLY when a
DIFFERENT domain confidently owns the id.
"""

from __future__ import annotations

from sibyl.execution.live_trader import settled_id_confidently_foreign


class _Plugin:
    def __init__(self, name):
        self.name = name


def _resolver(mapping):
    """get_plugin stub: cid → _Plugin(domain) per mapping, else None (unresolved)."""
    return lambda cid: _Plugin(mapping[cid]) if cid in mapping else None


CRYPTO_MAP = {
    "KXBTC-1": "crypto",
    "KXETH-1": "crypto",
    "KXCPI-1": "economics",
    "KXHIGH-1": "weather",
}


def test_foreign_domain_is_dropped():
    r = _resolver(CRYPTO_MAP)
    assert settled_id_confidently_foreign("KXCPI-1", "crypto", r) is True
    assert settled_id_confidently_foreign("KXHIGH-1", "crypto", r) is True


def test_native_domain_is_kept():
    r = _resolver(CRYPTO_MAP)
    assert settled_id_confidently_foreign("KXBTC-1", "crypto", r) is False
    assert settled_id_confidently_foreign("KXETH-1", "crypto", r) is False


def test_unresolved_id_is_kept():
    # no plugin claims it → we cannot be confident it's foreign → keep
    assert settled_id_confidently_foreign("KX-UNKNOWN", "crypto", _resolver(CRYPTO_MAP)) is False


def test_no_book_domain_fails_open():
    # the book's own domain is unknown → never drop anything
    r = _resolver(CRYPTO_MAP)
    assert settled_id_confidently_foreign("KXCPI-1", "", r) is False
    assert settled_id_confidently_foreign("KXCPI-1", None, r) is False


def test_no_resolver_fails_open():
    assert settled_id_confidently_foreign("KXCPI-1", "crypto", None) is False


def test_resolver_error_fails_open():
    def boom(_cid):
        raise RuntimeError("registry down")

    assert settled_id_confidently_foreign("KXCPI-1", "crypto", boom) is False


def test_unnamed_plugin_fails_open():
    # a plugin with no usable name → can't confidently attribute → keep
    assert settled_id_confidently_foreign("KXCPI-1", "crypto", lambda _c: _Plugin("")) is False
    assert settled_id_confidently_foreign("KXCPI-1", "crypto", lambda _c: _Plugin(None)) is False


def test_case_and_whitespace_insensitive():
    r = lambda _c: _Plugin("  Economics ")  # noqa: E731 — terse stub
    assert settled_id_confidently_foreign("KXCPI-1", " CRYPTO ", r) is True
    r2 = lambda _c: _Plugin("Crypto")  # noqa: E731
    assert settled_id_confidently_foreign("KXBTC-1", "crypto", r2) is False
