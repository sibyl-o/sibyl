# Settlement retry implementation plan

- Reproduce retry callbacks deadlocking on statistics and nested publication.
- Reproduce loss of an in-flight retry from concurrent persistence snapshots.
- Claim retry batches under the lock; invoke callbacks without it; reconcile
  individual outcomes atomically while retaining in-flight persistence evidence.
- Run local/PG bus, round-trip and consumer tests; lint/type/pre-push checks;
  obtain independent review and publish a draft successor to #2218.
