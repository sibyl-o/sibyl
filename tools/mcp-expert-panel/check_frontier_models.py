#!/usr/bin/env python3
"""Audit expert-panel default models vs each provider's live /models catalog.

Efficient "are we on the frontier?" check: reads the panel's own keys from the
repo-root .env (the same source server.py's key-bridge uses), queries each
provider's model-list endpoint, prints the CONFIGURED default alongside the
newest available models in that provider's flagship family, and flags drift.

Usage:  uv run python tools/mcp-expert-panel/check_frontier_models.py
Never prints keys. Read-only. Exit 0 always (advisory).
"""

from __future__ import annotations

import datetime
import json
import math
import pathlib
import re
import urllib.request

# Configured defaults — keep in sync with server.py's *_DEFAULT constants.
# (provider, key_env, models_url, auth_style, flagship_regex, configured_default)
_PROVIDERS = [
    ("grok", "GROK_API_KEY", "https://api.x.ai/v1/models", "bearer", r"^grok-\d", "grok-4.6"),
    # openai: intentionally absent — the leg runs on the codex CLI subscription, and this
    # auditor works by reading a provider's /models catalog (the documented reason for the
    # omission: docs/superpowers/specs/2026-08-04-panel-openai-codex-leg-design.md). What the
    # leg actually sends is pinned PER CALL from server.py's OPENAI_DEFAULT (gpt-6-astra
    # today); ~/.codex/config.toml is NOT authoritative for it, so refreshing this leg means
    # editing server.py, not the config.
    (
        "deepseek",
        "DEEPSEEK_API_KEY",
        "https://api.deepseek.com/models",
        "bearer",
        r"^deepseek",
        "deepseek-v4-pro",
    ),
    ("glm", "ZAI_API_KEY", "https://api.z.ai/api/paas/v4/models", "bearer", r"^glm-\d", "glm-5.3"),
    (
        "kimi",
        "MOONSHOT_API_KEY",
        "https://api.moonshot.ai/v1/models",
        "bearer",
        r"^kimi",
        "kimi-k3",
    ),
    # mistral: medium is the REASONING flagship (large is non-reasoning) -> match only medium.
    (
        "mistral",
        "MISTRAL_API_KEY",
        "https://api.mistral.ai/v1/models",
        "bearer",
        r"^mistral-medium",
        "mistral-medium-3.5",
    ),
    (
        "gemini",
        "GEMINI_API_KEY",
        "https://generativelanguage.googleapis.com/v1beta/models",
        "goog_header",
        r"gemini-\d.*(pro|ultra)",
        "gemini-3.1-pro-preview",
    ),
]


def _load_env() -> dict[str, str]:
    here = pathlib.Path(__file__).resolve()
    keys: dict[str, str] = {}
    for parent in here.parents:
        envf = parent / ".env"
        if not envf.exists():
            continue
        for line in envf.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            keys.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        break
    return keys


def _fetch_models(url: str, key: str, auth: str) -> list[dict]:
    """Return [{id, created, aliases}] — `created` is the release oracle, aliases collapse twins."""
    if auth == "goog_header":
        # Gemini: the key goes in the header the API accepts, never the URL (#2361).
        req = urllib.request.Request(url, headers={"x-goog-api-key": key})
    else:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 (trusted provider URLs)
        data = json.loads(r.read())
    # OpenAI-compatible: {"data":[{"id":...}]}; Gemini: {"models":[{"name":"models/..."}]}
    if "data" in data:
        return [
            {
                "id": m.get("id", ""),
                "created": m.get("created"),
                "aliases": list(m.get("aliases") or []),
            }
            for m in data["data"]
        ]
    if "models" in data:
        # Gemini's catalog carries no release timestamp — that family falls back to versions.
        return [
            {"id": m.get("name", "").removeprefix("models/"), "created": None, "aliases": []}
            for m in data["models"]
        ]
    return []


def _version_key(mid: str) -> tuple[float, ...]:
    nums = re.findall(r"\d+(?:\.\d+)?", mid)
    return tuple(float(n) for n in nums) if nums else (0.0,)


def _released(rec: dict) -> float | None:
    """Epoch seconds from a catalog record, or None.

    Accepts a numeric STRING as well as a number: OpenAI-compatible gateways serialise
    `created` both ways, and `dated` below is an all() — so ONE stringy record would drop the
    whole family back to the version heuristic with nothing printed but a quieter basis note.

    Non-finite is rejected on BOTH branches, not just the string one: float("nan"),
    float("inf") and overflow strings like "1e999" all parse without raising, and Python's own
    json module decodes a bare NaN/Infinity token to the float. A non-finite value is worse
    than an unparseable one here — `dated` counts it as dated, `inf` sorts above every real
    release, a `nan` makes the drift comparison silently False ("ok"), and `_day` raises: at
    the `basis` line when the bad record sorted newest (which `inf` guarantees), at the family
    listing otherwise. Both sit outside main()'s only try/except, which wraps _fetch_models.

    This rejects non-finite, not every unrepresentable number: a JSON integer too large for a
    float64 raises OverflowError out of math.isfinite here, exactly as it raised out of
    float() before. Same outcome, same call, unchanged by the finiteness guard.
    """
    c = rec.get("created")
    if isinstance(c, bool):  # bool is an int subclass; a flag here is not a timestamp
        return None
    if isinstance(c, str):
        try:
            c = float(c.strip())
        except ValueError:
            return None
    if isinstance(c, (int, float)):
        return float(c) if math.isfinite(c) else None
    return None


def _day(rec: dict) -> str:
    ts = _released(rec)
    return datetime.date.fromtimestamp(ts).isoformat() if ts else "?"


def _same_model(rec: dict, other_id: str) -> bool:
    """True when `other_id` is this record under another name (provider-declared alias).

    `aliases` is read as `.get(...) or []`, which treats a MISSING key and a present-but-null
    one alike — the same normalisation _fetch_models applies (`list(m.get("aliases") or [])`).
    Both matter: main() walks the family with next(), calling this until one record matches
    and against every member when none does, so a hand-built record or a gateway that
    serialises the field as JSON null would otherwise KeyError / TypeError on the first
    NON-matching id. The matching one short-circuits and never reaches the lookup.
    """
    return other_id == rec["id"] or other_id in (rec.get("aliases") or [])


def main() -> int:
    env = _load_env()
    print(f"{'provider':10} {'configured default':24} {'newest in family':24} drift?")
    print("-" * 78)
    for name, key_env, url, auth, fam_re, default in _PROVIDERS:
        key = env.get(key_env, "")
        if not key:
            print(f"{name:10} {default:24} {'(no key in .env)':24} ?")
            continue
        try:
            models = _fetch_models(url, key, auth)
        except Exception as exc:  # noqa: BLE001
            print(f"{name:10} {default:24} ERROR: {str(exc)[:30]:24} ?")
            continue
        fam = [m for m in models if re.search(fam_re, m["id"])]
        if not fam:
            print(f"{name:10} {default:24} {'(none matched)':24} ?")
            continue
        # Rank by RELEASE DATE when the provider dates its catalog. `created` is the
        # provider's own authority; a version parsed out of the id is an inference, and
        # _version_key infers badly — it reads the date fragment in "grok-4.20-0309" as a
        # version component (4.2, 309.0) and collapses "glm-5.30" onto "glm-5.3" (both
        # (5.3,)). It happens to order today's grok catalog correctly, so this is a
        # robustness change, not a repair of a live mis-ranking.
        dated = all(_released(m) is not None for m in fam)
        # Tertiary -len(id) is a DISPLAY tie-break, not a capability ranking: among ids of
        # equal date and equal parsed version it shows the shortest, which keeps a same-day
        # cheap tier (glm-5.3-flash) from being nominated over the flagship it shadows. It
        # would pick wrong on a pair like deepseek-chat/deepseek-reasoner, so it must never
        # be read as "this model is better". Ascending sort, newest is last.
        if dated:

            def rank(m: dict) -> tuple:
                return (_released(m), _version_key(m["id"]), -len(m["id"]))
        else:

            def rank(m: dict) -> tuple:
                return (_version_key(m["id"]), -len(m["id"]))

        fam.sort(key=rank)
        cur = next((m for m in fam if _same_model(m, default)), None)
        newest = fam[-1]
        # A tie is not drift. z.ai ships glm-5.3 and its cheap glm-5.3-flash on the same day,
        # and every mistral-medium-* id shares one release stamp — without this the report
        # would nominate the cheap sibling as "newest" and invite a downgrade.
        if cur is not None and rank(cur) == rank(newest):
            newest = cur
        if newest["id"] == default:
            drift = "ok"
        elif cur is not None and _same_model(newest, default):
            drift = "ok (alias)"  # one model wearing two names
        elif cur is None:
            drift = "⚠️ default not in catalog"
        elif dated:
            drift = "⚠️ NEWER" if _released(newest) > _released(cur) else "ok"
        else:
            drift = "⚠️ NEWER" if _version_key(newest["id"]) > _version_key(default) else "ok"
        basis = f"released {_day(newest)}" if dated else "version heuristic"
        print(f"{name:10} {default:24} {newest['id']:24} {drift}  [{basis}]")
        listing = ", ".join("{}({})".format(m["id"], _day(m)) for m in fam)
        print(f"           family: {listing}")
    print(
        "\nRanking is by the provider's own release date where the catalog has one, so a "
        "higher-looking version number no longer wins. 'ok (alias)' means the newest entry IS "
        "the configured model under another name. Bump the *_DEFAULT in server.py — and its "
        "reasoning gate — then /mcp reconnect."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
