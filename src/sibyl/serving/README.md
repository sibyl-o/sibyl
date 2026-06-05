# Model Serving

Optional gRPC layer for **remote DL-expert inference**: a model-serving server (GPU machine) loads trained models from the Sibyl registry and answers prediction requests from a thin client (trading machine), batching multiple expert predictions into a single round-trip. Exists so the trading host doesn't need a GPU or the heavy DL deps to consult crypto deep-learning experts — and so all loaded experts can be queried in one `EnsemblePredict` call.

Optional dependency: install with `pip install 'sibyl[serving]'` (pulls in `grpcio`). All entry points import-guard on grpc and raise a clear `ImportError` if it's missing.

## Architecture

```
  GPU machine                                  Trading machine
┌───────────────────────────┐                ┌──────────────────────────┐
│  ModelServingServer        │                │  ModelServingClient      │
│   ├─ ModelLoader           │   gRPC (proto) │   .predict(...)          │
│   │   └─ ModelHandle       │ <───────────── │   .ensemble_predict([..])│
│   │       (predict dispatch│                │   (drop-in for local     │
│   │        xgboost/pytorch)│  prob / probs  │    inference)            │
│   └─ models/ registry  ────┼──────────────> │                          │
└───────────────────────────┘                └──────────────────────────┘
        port 50051 (default)
```

Flow: a trainer writes a `serving_manifest.json` next to its artifacts → `ModelLoader` resolves the model dir, reads the manifest to pick the framework, and dynamically imports the right loader class → `ModelHandle` wraps the loaded model and dispatches `predict()` to the framework- and input-shape-appropriate path → `ModelServingServer` holds handles keyed by `"domain/model_name"` and enforces a per-call timeout → `ModelServingClient` calls it (in-process today; see Status) and returns a probability, or `None`/`{}` on any failure.

## Component Table

| File / Module | Purpose |
|---------------|---------|
| `server.py` | `ModelServingServer`: holds loaded `ModelHandle`s keyed by `"domain/model_name"`; `load_model`/`unload_model`, `predict` (+ async `predict_async`), `ensemble_predict` (multi-expert, per-expert failures swallowed), `list_models`, `health_check` (reports GPU mem via torch). Enforces `predict_timeout_seconds`, raising `TimeoutError`. |
| `client.py` | `ModelServingClient`: drop-in for local inference; `predict` returns `None` on failure, `ensemble_predict` returns `{}` on failure. `connect()` does a 2.0s `channel_ready_future` health check; `connect_to_server()` wires an in-process server for tests/local serving. |
| `model_loader.py` | `ModelLoader` + `ModelHandle`. `ModelLoader.load_model` resolves the dir, detects framework (manifest → `model.json` ⇒ xgboost), dynamically imports the model class, `gc.collect()`s, and warns on low memory. `ModelHandle.predict` dispatches xgboost / pytorch-features / pytorch-sequence. |
| `manifest.py` | `ServingManifest` (+ `InputSpec`, `OutputSpec`, `DeviceRequirements`): JSON deployment metadata written by trainers alongside artifacts. `save`/`load`, plus `to_triton_config()` emitting a `config.pbtxt`-shaped dict for a future Triton migration. |
| `proto/sibyl_serving.proto` | gRPC contract: service `SibylModelServing` with 7 RPCs (`Predict`, `BatchPredict`, `EnsemblePredict`, `ListModels`, `LoadModel`, `UnloadModel`, `HealthCheck`) and messages (`ModelId`, `FeatureVector`, `FeatureSequence`, `PredictResponse`, etc.). `FeatureSequence` carries flattened `lookback * n_features`. |

## Model loading

`ModelLoader._resolve_dir` tries, in order: `models/{domain}_{version}/{model_name}` (when `version` set) → `models/{domain}/{model_name}` → `models/{model_name}`; first existing wins, else `FileNotFoundError`.

Framework detection: a `serving_manifest.json` sets `framework` explicitly; otherwise a bare `model.json` ⇒ `xgboost`; the default is `pytorch`. PyTorch models are loaded via a hardcoded `loader_map` of seven crypto DL experts — `tft`, `mamba`, `wavenet`, `kan`, `patch_tst`, `chronos_lite`, `itransformer` — each `(module_path, class_name)` imported dynamically and constructed via `cls.load(model_dir)`. An unknown `model_name` raises `ValueError`. PyTorch loads require a `config.json` in the model dir.

`ModelHandle.predict` shape dispatch:
- `xgboost` → `predict_proba`, returns `proba[0][1]` (positive-class probability).
- `pytorch` + `sequence is not None and lookback > 0` → reshape flat values to `(lookback, n_features)`, call `predict_single`.
- `pytorch` flat features → `predict_proba` else `predict_single`; missing both ⇒ `AttributeError`.

## Thresholds / knobs / gotchas

| Knob | Default | Where | Notes |
|------|---------|-------|-------|
| `port` | `50051` | `ModelServingServer` / `ModelServingClient` (`localhost:50051`) | server bind / client target |
| `predict_timeout_seconds` | `10.0` | `ModelServingServer` | exceeding it raises `TimeoutError` (sync and async paths) |
| `max_workers` | `4` | `ModelServingServer` | thread pool sizing |
| `timeout_seconds` | `5.0` | `ModelServingClient` | per-call client timeout |
| `retry_count` | `2` | `ModelServingClient` | client retry budget |
| `use_tls` | `False` | `ModelServingClient` | `False` ⇒ `grpc.insecure_channel` (safe only on localhost); set `True` for over-the-network `secure_channel` + `ssl_channel_credentials()` |
| low-memory warn | `< 500 MB` | `ModelLoader._check_available_memory` | reads `/proc/meminfo`; silently skipped on non-Linux (no `/proc`) |
| Triton `max_batch_size` | `32` | `ServingManifest.to_triton_config()` | stub for future Triton config |

Gotchas:
- **Client gRPC path is a stub.** Only the in-process server path (`connect_to_server`) is wired; the wire-protocol branches in `client.py` carry `# gRPC call would go here in full implementation` and return `None` / `{}`. The `.proto` defines the contract but no generated `*_pb2.py` stubs are checked in (the package ships only the `.proto` and an empty `proto/__init__.py`).
- **`ensemble_predict` is failure-tolerant by design** — a failing expert is logged at debug and dropped from the result dict; callers must tolerate missing keys.
- **`load_model` never raises** — it catches all exceptions, logs, and returns `False`.
- **Fail-soft client** — when not connected (or grpcio absent), `connect()` returns `False`, `predict()` returns `None`, `ensemble_predict()` returns `{}`; the client is meant to degrade to local inference, not error.
- Production deployment is a systemd unit: `deploy/systemd/sibyl-model-server.service`. Launch directly via `python -m sibyl.serving.server --model-dir models/ --port 50051`.

## See also

- CLAUDE.md Module Map → `src/sibyl/serving/` ("gRPC model serving").
- `docs/KEY_CLASSES.md` for the full class catalog.
- DL experts loaded here live under `src/sibyl/domains/crypto/` (TFT, Mamba, WaveNet, KAN, PatchTST, ChronosLite, iTransformer).
