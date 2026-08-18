## Summary

- **Root cause (OPS #2896):** `sibyl-weekly-pm-letter.service` sets `SIBYL_LLM_BACKEND=ollama`. When Ollama is down or `llama3.1:8b` is not pulled, `OllamaError` (a subclass of `LLMBackendError`) propagated uncaught from `run_weekly_letter()`, crashing the service with exit 1.
- **Fix:** Wrap the `client.messages.create()` call in a `try/except LLMBackendError`. On backend failure, write a degraded stub that embeds the raw digest and an operator recovery hint (`systemctl restart ollama` / `ollama pull llama3.1:8b`). Service exits 0 whenever data collection succeeds.
- **Test:** Added `test_run_weekly_letter_llm_backend_error_writes_degraded_stub`.

## Test plan

- [ ] `uv run pytest tests/unit/scripts/test_weekly_pm_letter.py -v` — 5 passed
- [ ] `just pre-push` — clean (fastapi missing in portal drift check is pre-existing, unrelated)
- [ ] On gmk: verify `systemctl status sibyl-weekly-pm-letter` exits 0 even with Ollama down
