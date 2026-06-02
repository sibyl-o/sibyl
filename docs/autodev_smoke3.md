# Autodev Smoke 3

The Sibyl autonomous dev loop turns `(auto-dev)`-tagged items in TODOS.md into a dispatch queue that a resilient Claude worker drains unattended, iterating each change against `just pre-push` until the gates pass. It then opens a PR and, on the safe path, auto-merges — closing the settlement → research → implementation → deploy flywheel without operator intervention.
