# Serving

gRPC model serving for remote DL-expert inference — a GPU-machine server fronting a drop-in client on the trading machine, batching multiple expert predictions into one round-trip. Optional dependency: `pip install 'sibyl[serving]'`.

> **Status (2026-06-04): DEFERRED SCAFFOLD.** Intentionally incomplete — `server.py` has no `__main__`, the `proto/` stubs are never generated (no committed `*_pb2*.py`), and the client/server gRPC wire path is stubbed (in-process only). Placeholder for a future GPU-offload path once ≥5 DL experts justify it. Not an ADR-005 deferral.

## Components

| Module | Purpose |
|--------|---------|
| `server.py` | `ModelServingServer` — loads models, `predict`/`predict_async` (with timeout), `ensemble_predict` (multi-expert one call), `list_models`, `health_check` (reports GPU memory). No `__main__` entrypoint. |
| `client.py` | `ModelServingClient` — drop-in for local inference with graceful fallback when the server is unavailable. `connect`/`connect_to_server` (in-process), `predict`, `ensemble_predict`, `health_check`, `list_models`. gRPC wire calls are TODO stubs. |
| `model_loader.py` | `ModelLoader` resolves a model dir by domain/name/version and loads by framework; explicit versions never fall back to unversioned directories. `ModelHandle` retains the resolved loaded directory and validated manifest version (unknown without a manifest), and dispatches `predict` for xgboost / PyTorch flat-feature / PyTorch sequence inputs. Maps crypto DL model names (tft, mamba, wavenet, kan, patch_tst, chronos_lite, itransformer) to their loader classes. |
| `manifest.py` | `ServingManifest` (+ `InputSpec`/`OutputSpec`/`DeviceRequirements`) — JSON deployment metadata written alongside model artifacts; `save`/`load` and `to_triton_config` stub for future Triton migration. |
| `proto/sibyl_serving.proto` | gRPC service/message definitions (stubs not generated). |

## Notes

- The dead `sibyl-model-server.service` unit was removed 2026-06-04.
- Completing this path needs a `__main__`, `grpc_tools.protoc` codegen, and a real DL-expert caller.
- `list_models()` reports identity captured by the loader, including `artifact_dir`;
  it does not reread the registry or mutable on-disk manifest. A manifest must
  match the requested domain/name and any explicit version. Failed reloads leave
  the old handle and its identity intact. With no manifest, `version` is empty,
  even when a requested version appears in the directory name.
- This is local, manifest-backed provenance, not an artifact-content attestation
  or confirmation that a production paper daemon loaded a promoted model. A
  registry flip or accepted systemd command cannot establish that confirmation.
