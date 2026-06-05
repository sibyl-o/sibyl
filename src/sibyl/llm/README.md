# LLM Backends

Pluggable LLM clients that mimic the `anthropic` SDK's `messages.create()` shape so callers can swap backends via environment variables with no code changes. `factory.get_llm_client()` is the entry point; it routes on `SIBYL_LLM_BACKEND` (`ollama` / `claude_api` / `claude_cli`, default `claude_cli`, with legacy `SIBYL_CLAUDE_BACKEND` fallback).

## Components

| Module | Purpose |
|--------|---------|
| `factory.py` | `get_llm_client()` — selects the backend from env and returns an `anthropic.Anthropic`-shaped client (Ollama, per-call API, or subscription CLI). |
| `local_client.py` | `OllamaClient` — drop-in client backed by a local Ollama server (default `http://localhost:11434`). Translates Claude model names / intent strings (`fast`/`quality`/`code`/`vision`) to local Ollama tags; raises `OllamaError` on transport/HTTP failures. |
| `batch_jobs/llm_batch_runner.py` | `run_batch()` / `BatchResult` — serial runner for overnight/weekly batch jobs: iterates items through a prompt template, calls the LLM, and parses JSON out of the response (graceful fallback on malformed JSON). |

## Notes

- The Ollama backend targets local 7-8B/70B models on the GMK box (ROCm iGPU or CPU); timeouts are generous and tunable via `SIBYL_OLLAMA_{URL,READ_TIMEOUT,CONNECT_TIMEOUT}`.
- The batch runner default model name is a Claude tag that `OllamaClient.resolve_model()` maps to `llama3.3:70b-instruct-q4_K_M` on GMK; tokens/s is not a constraint for these once-a-day jobs.
- Consumers: `scripts/overnight_*.py`, `scripts/weekly_pm_letter.py`, `scripts/kalshi_reindex.py`, and the `optim` reflective mutator.
