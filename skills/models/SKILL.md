---
name: models
description: Model registry snapshot — which version is production vs canary/shadow per domain, with the headline metric. Use when the user asks "what models are live", "which version is in production", "any canaries", or "model registry status".
allowed-tools: [mcp__sibyl__sibyl_models]
---

# /models — Registry: production vs canary/shadow

Call `mcp__sibyl__sibyl_models` (list of registry rows: `model_id`, `domain`,
`version`, `status`, metrics, `trained_at`).

Telegram-friendly: no markdown bold/italic, no code fences. Metrics verbatim — if a
metric is null for a model, omit it (rankers populate `rank_ic`, classifiers
populate `auc`/`accuracy`; Bayesian models have neither).

If the list is empty: output `🟢 model registry empty` and stop.

1. One line per PRODUCTION model (`status` production), grouped by `domain`:
   `🏛️ <domain> <model_id> · <headline> · trained <trained_at date>`
   headline = `rank_ic` for rankers (e.g. equities v7), else `auc`/`accuracy`.
2. Non-production (canary / shadow) models, one line each, cap at 5:
   `   🧪 <model_id> (<status>) · <headline metric>`
3. Deprecated models: a count only — `   🗑️ <N> deprecated`.

End with `🎯 <P> production · <C> shadow/canary across <D> domains`.
