# Autonomous Dev Loop — Smoke Note

The Sibyl autonomous dev loop runs unattended development by pulling `(auto-dev)`-tagged items from `TODOS.md` into a dispatch queue, then iterating on each with a resilient Claude session that waits out rate limits and validates its work against `just pre-push`. Once the local gates pass it opens a pull request and, for changes on safe paths, auto-merges — closing the edit → verify → PR → merge cycle without operator intervention.
