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

import json
import pathlib
import re
import urllib.request

# Configured defaults — keep in sync with server.py's *_DEFAULT constants.
# (provider, key_env, models_url, auth_style, flagship_regex, configured_default)
_PROVIDERS = [
    ("grok", "GROK_API_KEY", "https://api.x.ai/v1/models", "bearer", r"^grok-\d", "grok-4.6"),
    # openai: intentionally absent — the leg runs on the codex CLI subscription
    # (gpt-5.6-sol); freshness is governed by ~/.codex/config.toml, not an API listing.
    (
        "deepseek",
        "DEEPSEEK_API_KEY",
        "https://api.deepseek.com/models",
        "bearer",
        r"^deepseek",
        "deepseek-v4-pro",
    ),
    ("glm", "ZAI_API_KEY", "https://api.z.ai/api/paas/v4/models", "bearer", r"^glm-\d", "glm-5.2"),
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
        "query",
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


def _fetch_models(url: str, key: str, auth: str) -> list[str]:
    if auth == "query":
        req = urllib.request.Request(f"{url}?key={key}")
    else:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    with urllib.request.urlopen(req, timeout=20) as r:  # noqa: S310 (trusted provider URLs)
        data = json.loads(r.read())
    # OpenAI-compatible: {"data":[{"id":...}]}; Gemini: {"models":[{"name":"models/..."}]}
    if "data" in data:
        return [m.get("id", "") for m in data["data"]]
    if "models" in data:
        return [m.get("name", "").removeprefix("models/") for m in data["models"]]
    return []


def _version_key(mid: str) -> tuple[float, ...]:
    nums = re.findall(r"\d+(?:\.\d+)?", mid)
    return tuple(float(n) for n in nums) if nums else (0.0,)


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
        fam = sorted((m for m in models if re.search(fam_re, m)), key=_version_key)
        newest = fam[-1] if fam else "(none matched)"
        drift = "⚠️ NEWER" if fam and _version_key(newest) > _version_key(default) else "ok"
        print(f"{name:10} {default:24} {newest:24} {drift}")
        if fam:
            print(f"           family: {', '.join(fam)}")
    print(
        "\nNote: 'newest in family' is a version-number heuristic over the flagship regex — "
        "eyeball it (a *-mini/*-fast/preview can sort high). Bump the *_DEFAULT in server.py, "
        "then /mcp reconnect."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
