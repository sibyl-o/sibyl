"""Final-11 commit (ae72fdb) structural integrity verification.

Mechanically verifies every contract, wiring point, and structural invariant
from the Final-11 commit — files exist, imports resolve, interfaces match,
cross-module wiring is live, research registry is consistent, and DL models
can instantiate and predict on synthetic data.

Runs only with: ``uv run pytest tests/integration/test_final11_integrity.py -v -o "addopts="``
"""

from __future__ import annotations

import importlib
import inspect
import json
import shutil
import subprocess
import time
from pathlib import Path

import numpy as np
import pytest

ROOT = Path(__file__).resolve().parents[2]

try:
    import torch  # noqa: F401

    HAS_TORCH = True
except ImportError:
    HAS_TORCH = False

# ---------------------------------------------------------------------------
# 1. File Existence & Size
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.parametrize(
    "path,min_lines",
    [
        # Learning modules
        ("src/sibyl/learning/device.py", 100),
        ("src/sibyl/learning/temporal_contrastive.py", 250),
        ("src/sibyl/learning/transformer_expert.py", 300),
        ("src/sibyl/learning/transformer_trainer.py", 150),
        ("src/sibyl/learning/multi_task.py", 350),
        ("src/sibyl/learning/multi_task_trainer.py", 120),
        # Crypto domain
        ("src/sibyl/domains/crypto/diffusion_model.py", 350),
        ("src/sibyl/domains/crypto/diffusion_trainer.py", 180),
        ("src/sibyl/domains/crypto/fincast_expert.py", 300),
        ("src/sibyl/domains/crypto/gnn_model.py", 400),
        ("src/sibyl/domains/crypto/gnn_trainer.py", 200),
        ("src/sibyl/domains/crypto/rag_assistant.py", 250),
        ("src/sibyl/domains/crypto/chart_vision.py", 200),
        ("src/sibyl/domains/crypto/onchain_llm.py", 200),
        # Serving
        ("src/sibyl/serving/__init__.py", 5),
        ("src/sibyl/serving/manifest.py", 80),
        ("src/sibyl/serving/model_loader.py", 120),
        ("src/sibyl/serving/server.py", 120),
        ("src/sibyl/serving/client.py", 100),
        ("src/sibyl/serving/proto/__init__.py", 0),
        ("src/sibyl/serving/proto/sibyl_serving.proto", 60),
        # OCaml
        ("ocaml/lib/contract/combinator.ml", 150),
        ("ocaml/lib/pricing/exotic.ml", 300),
        ("ocaml/test/test_combinator.ml", 100),
        ("ocaml/test/test_exotic.ml", 150),
        # Unit tests
        ("tests/unit/learning/test_device.py", 50),
        ("tests/unit/learning/test_temporal_contrastive.py", 100),
        ("tests/unit/learning/test_transformer_expert.py", 200),
        ("tests/unit/learning/test_multi_task.py", 250),
        ("tests/unit/domains/crypto/test_diffusion_model.py", 200),
        ("tests/unit/domains/crypto/test_fincast_expert.py", 100),
        ("tests/unit/domains/crypto/test_gnn_model.py", 250),
        ("tests/unit/domains/crypto/test_rag_assistant.py", 150),
        ("tests/unit/domains/crypto/test_chart_vision.py", 100),
        ("tests/unit/domains/crypto/test_onchain_llm.py", 150),
        ("tests/unit/serving/test_serving.py", 250),
    ],
    ids=lambda p: p if isinstance(p, str) else "",
)
def test_file_exists_with_min_lines(path: str, min_lines: int) -> None:
    """Every Final-11 file exists and has non-trivial content."""
    full = ROOT / path
    assert full.exists(), f"{path} does not exist"
    lines = full.read_text().splitlines()
    assert len(lines) >= min_lines, f"{path}: expected >= {min_lines} lines, got {len(lines)}"


# ---------------------------------------------------------------------------
# 2. Import Contracts
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestImportContracts:
    """Every public class/function can be imported from the expected path."""

    # -- Learning ----------------------------------------------------------

    def test_import_device_manager(self) -> None:
        from sibyl.learning.device import DeviceConfig, DeviceManager, get_device

        assert callable(get_device)
        assert DeviceManager is not None
        assert DeviceConfig is not None

    def test_import_ts2vec(self) -> None:
        from sibyl.learning.temporal_contrastive import TS2VecConfig, TS2VecEncoder

        assert TS2VecEncoder is not None
        assert TS2VecConfig is not None

    def test_import_transformer_xl(self) -> None:
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            TransformerXLExpert,
        )

        assert TransformerXLExpert is not None
        assert TransformerXLConfig is not None

    def test_import_transformer_trainer(self) -> None:
        from sibyl.learning.transformer_trainer import TransformerXLTrainer

        assert TransformerXLTrainer is not None

    def test_import_multi_task(self) -> None:
        from sibyl.learning.multi_task import MultiTaskConfig, MultiTaskModel

        assert MultiTaskModel is not None
        assert MultiTaskConfig is not None

    def test_import_multi_task_trainer(self) -> None:
        from sibyl.learning.multi_task_trainer import MultiTaskTrainer

        assert MultiTaskTrainer is not None

    # -- Crypto ------------------------------------------------------------

    def test_import_diffusion(self) -> None:
        pytest.importorskip("torch")
        from sibyl.domains.crypto.diffusion_model import (
            DiffusionConfig,
            DiffusionForecaster,
        )

        assert DiffusionForecaster is not None
        assert DiffusionConfig is not None

    def test_import_diffusion_trainer(self) -> None:
        pytest.importorskip("torch")
        from sibyl.domains.crypto.diffusion_trainer import DiffusionTrainer

        assert DiffusionTrainer is not None

    def test_import_fincast(self) -> None:
        from sibyl.domains.crypto.fincast_expert import FinCastConfig, FinCastExpert

        assert FinCastExpert is not None
        assert FinCastConfig is not None

    def test_import_gnn(self) -> None:
        from sibyl.domains.crypto.gnn_model import GNNConfig, GNNCryptoModel

        assert GNNCryptoModel is not None
        assert GNNConfig is not None

    def test_import_gnn_trainer(self) -> None:
        from sibyl.domains.crypto.gnn_trainer import GNNTrainer

        assert GNNTrainer is not None

    def test_import_rag(self) -> None:
        from sibyl.domains.crypto.rag_assistant import (
            CryptoRAGAssistant,
            RAGConfig,
            RAGResponse,
        )

        assert CryptoRAGAssistant is not None
        assert RAGConfig is not None
        assert RAGResponse is not None

    def test_import_chart_vision(self) -> None:
        from sibyl.domains.crypto.chart_vision import (
            ChartAnalysis,
            ChartPatternVLM,
            ChartVisionConfig,
        )

        assert ChartPatternVLM is not None
        assert ChartVisionConfig is not None
        assert ChartAnalysis is not None

    def test_import_onchain_llm(self) -> None:
        from sibyl.domains.crypto.onchain_llm import (
            OnChainLLMAnalyzer,
            OnChainLLMConfig,
            OnChainSignal,
        )

        assert OnChainLLMAnalyzer is not None
        assert OnChainLLMConfig is not None
        assert OnChainSignal is not None

    # -- Serving -----------------------------------------------------------

    def test_import_serving_manifest(self) -> None:
        from sibyl.serving import ServingManifest
        from sibyl.serving.manifest import (
            DeviceRequirements,
            InputSpec,
            OutputSpec,
        )

        assert ServingManifest is not None
        assert InputSpec is not None
        assert OutputSpec is not None
        assert DeviceRequirements is not None

    def test_import_serving_loader(self) -> None:
        from sibyl.serving.model_loader import ModelHandle, ModelLoader

        assert ModelHandle is not None
        assert ModelLoader is not None

    def test_import_serving_server(self) -> None:
        from sibyl.serving.server import ModelServingServer

        assert ModelServingServer is not None

    def test_import_serving_client(self) -> None:
        from sibyl.serving.client import ModelServingClient

        assert ModelServingClient is not None

    # -- Config ------------------------------------------------------------

    def test_import_serving_config(self) -> None:
        from sibyl.config.schema import ServingConfig, SibylConfig

        cfg = SibylConfig()
        assert hasattr(cfg, "serving")
        assert isinstance(cfg.serving, ServingConfig)


# ---------------------------------------------------------------------------
# 3. Method / Attribute Contracts
# ---------------------------------------------------------------------------


def _resolve_cls(cls_path: str) -> type:
    """Import 'module.path:ClassName' → class object.

    Skips with pytest.skip when an optional dependency (e.g. torch) is missing.
    """
    mod_path, cls_name = cls_path.rsplit(":", 1)
    try:
        mod = importlib.import_module(mod_path)
    except (ImportError, AttributeError) as exc:
        pytest.skip(f"Cannot import {mod_path}: {exc}")
    cls = getattr(mod, cls_name, None)
    if cls is None:
        pytest.skip(f"{cls_name} is None in {mod_path} (optional dependency missing?)")
    return cls


@pytest.mark.integration
@pytest.mark.parametrize(
    "cls_path,expected_methods,expected_properties",
    [
        (
            "sibyl.learning.device:DeviceManager",
            ["get", "reset", "select_device", "device_info"],
            [],
        ),
        (
            "sibyl.learning.temporal_contrastive:TS2VecEncoder",
            ["pretrain", "encode", "save", "load"],
            ["is_fitted", "embed_dim"],
        ),
        (
            "sibyl.learning.transformer_expert:TransformerXLExpert",
            ["fit", "predict_proba", "predict_single", "save", "load"],
            ["is_fitted", "lookback"],
        ),
        (
            "sibyl.learning.transformer_trainer:TransformerXLTrainer",
            ["train"],
            [],
        ),
        (
            "sibyl.learning.multi_task:MultiTaskModel",
            [
                "fit",
                "predict",
                "predict_single",
                "get_shared_representation",
                "freeze_backbone",
                "unfreeze_backbone",
                "save",
                "load",
            ],
            ["is_fitted", "domains"],
        ),
        (
            "sibyl.learning.multi_task_trainer:MultiTaskTrainer",
            ["train", "train_from_arrays"],
            [],
        ),
        (
            "sibyl.domains.crypto.diffusion_model:DiffusionForecaster",
            ["fit", "predict_proba", "predict_single", "save", "load"],
            ["is_fitted", "lookback"],
        ),
        (
            "sibyl.domains.crypto.diffusion_trainer:DiffusionTrainer",
            ["train"],
            [],
        ),
        (
            "sibyl.domains.crypto.fincast_expert:FinCastExpert",
            ["fit", "predict_proba", "predict_single", "save", "load"],
            ["is_fitted", "lookback"],
        ),
        (
            "sibyl.domains.crypto.gnn_model:GNNCryptoModel",
            ["fit", "predict_proba", "predict_single", "save", "load"],
            ["is_fitted", "lookback"],
        ),
        (
            "sibyl.domains.crypto.gnn_trainer:GNNTrainer",
            ["train"],
            [],
        ),
        (
            "sibyl.domains.crypto.rag_assistant:CryptoRAGAssistant",
            ["index_corpus", "query", "analyze_protocol", "save_index", "load_index"],
            ["config"],
        ),
        (
            "sibyl.domains.crypto.chart_vision:ChartPatternVLM",
            ["render_chart", "analyze_chart", "extract_features"],
            ["config"],
        ),
        (
            "sibyl.domains.crypto.onchain_llm:OnChainLLMAnalyzer",
            [
                "analyze_whale_movements",
                "analyze_exchange_flows",
                "analyze_network_health",
                "extract_features",
            ],
            ["config"],
        ),
        (
            "sibyl.serving.manifest:ServingManifest",
            ["save", "load", "to_triton_config"],
            [],
        ),
        (
            "sibyl.serving.model_loader:ModelLoader",
            ["load_model"],
            [],
        ),
        (
            "sibyl.serving.server:ModelServingServer",
            [
                "load_model",
                "unload_model",
                "predict",
                "ensemble_predict",
                "list_models",
                "health_check",
            ],
            [],
        ),
        (
            "sibyl.serving.client:ModelServingClient",
            [
                "predict",
                "ensemble_predict",
                "health_check",
                "list_models",
                "connect_to_server",
                "connect",
            ],
            ["connected"],
        ),
    ],
    ids=lambda p: p if isinstance(p, str) and ":" in p else "",
)
def test_class_has_expected_api(
    cls_path: str,
    expected_methods: list[str],
    expected_properties: list[str],
) -> None:
    """Each class exposes the documented public interface."""
    cls = _resolve_cls(cls_path)
    for method in expected_methods:
        attr = getattr(cls, method, None)
        assert attr is not None, f"{cls_path} missing method '{method}'"
        # Must be callable (method, classmethod, staticmethod) or descriptor
        assert callable(attr) or isinstance(
            inspect.getattr_static(cls, method), (classmethod, staticmethod)
        ), f"{cls_path}.{method} is not callable"
    for prop in expected_properties:
        attr = inspect.getattr_static(cls, prop, None)
        assert attr is not None, f"{cls_path} missing property '{prop}'"
        assert isinstance(attr, property), (
            f"{cls_path}.{prop} should be a @property, got {type(attr).__name__}"
        )


# ---------------------------------------------------------------------------
# 4. Cross-Module Wiring
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestCrossModuleWiring:
    """Integration points between new and existing modules actually work."""

    def test_device_get_device_returns_valid(self) -> None:
        """get_device() returns a usable device string or torch.device.

        ``mps`` covers Apple Silicon (Mac M-series) which is the Mac dev
        runner's default torch device. Production gmk-nucbox runners
        return ``cuda`` / ``rocm`` / ``hip`` / ``cpu``.
        """
        from sibyl.learning.device import get_device

        dev = get_device()
        assert dev is not None
        dev_str = str(dev)
        assert any(tok in dev_str for tok in ("cpu", "cuda", "rocm", "hip", "mps")), (
            f"Unexpected device: {dev_str}"
        )

    def test_existing_trainers_import_device(self) -> None:
        """All DL trainer modules use get_device from device.py."""
        trainers = [
            "sibyl.domains.crypto.chronos_lite",
            "sibyl.domains.crypto.deep_hedge_trainer",
            "sibyl.domains.crypto.itransformer_trainer",
            "sibyl.domains.crypto.kan_trainer",
            "sibyl.domains.crypto.mamba_trainer",
            "sibyl.domains.crypto.patch_tst_trainer",
            "sibyl.domains.crypto.tft_trainer",
            "sibyl.domains.crypto.wavenet_trainer",
            "sibyl.domains.crypto.diffusion_trainer",
            "sibyl.learning.transformer_trainer",
        ]
        for mod_path in trainers:
            mod = importlib.import_module(mod_path)
            src = inspect.getsource(mod)
            assert "from sibyl.learning.device import get_device" in src, (
                f"{mod_path} does not import get_device from sibyl.learning.device"
            )

    def test_crypto_model_loads_new_experts(self) -> None:
        """Crypto model's expert specs reference all 4 expert modules.

        Originally read ``CryptoPredictionModel`` class source. The class
        was refactored — expert specs are now module-level
        ``_ExpertSpec(...)`` constants outside the class body (see
        ``sibyl/domains/crypto/model.py`` lines 35-200). Checking the
        full module source covers the new structure.
        """
        import sibyl.domains.crypto.model as model_mod

        src = inspect.getsource(model_mod)
        for expert in [
            "diffusion_model",
            "transformer_expert",
            "fincast_expert",
            "gnn_model",
        ]:
            assert expert in src, f"crypto model missing loading block for {expert}"

    def test_crypto_trainer_has_new_expert_flags(self) -> None:
        """The crypto trainer surface references all 4 DL trainer classes.

        Originally read ``CryptoModelTrainer`` class source, but the
        DL trainers were extracted into ``crypto/training/dl_experts.py``
        (refactor — keeps the XGBoost orchestrator separate from torch
        imports). The class source no longer mentions them by name;
        the module-level ``dl_experts`` is where they live now.
        """
        import sibyl.domains.crypto.trainer as trainer_mod
        from sibyl.domains.crypto.training import dl_experts as dl_mod

        combined = inspect.getsource(trainer_mod) + inspect.getsource(dl_mod)
        for name in [
            "DiffusionTrainer",
            "TransformerXLTrainer",
            "FinCastExpert",
            "GNNTrainer",
        ]:
            assert name in combined, f"crypto trainer surface missing {name} reference"

    def test_serving_manifest_roundtrip(self, tmp_path: Path) -> None:
        """ServingManifest save → load preserves all fields."""
        from sibyl.serving.manifest import (
            DeviceRequirements,
            InputSpec,
            OutputSpec,
            ServingManifest,
        )

        original = ServingManifest(
            model_name="test-model",
            domain="crypto",
            version="v1",
            framework="pytorch",
            artifact_files=["model.pt", "config.json"],
            input_spec=InputSpec(n_features=32, lookback=30),
            output_spec=OutputSpec(),
            device_requirements=DeviceRequirements(min_vram_mb=512),
            metadata={"note": "integrity test"},
        )
        save_path = tmp_path / "manifest.json"
        original.save(str(save_path))
        assert save_path.exists()

        loaded = ServingManifest.load(str(save_path))
        assert loaded.model_name == "test-model"
        assert loaded.domain == "crypto"
        assert loaded.version == "v1"
        assert loaded.framework == "pytorch"
        assert loaded.artifact_files == ["model.pt", "config.json"]
        assert loaded.input_spec.n_features == 32
        assert loaded.input_spec.lookback == 30
        assert loaded.device_requirements.min_vram_mb == 512
        assert loaded.metadata == {"note": "integrity test"}

    def test_serving_server_load_list_health(self) -> None:
        """Server instantiation, list_models, and health_check work."""
        try:
            import grpcio  # noqa: F401
        except ImportError:
            pytest.skip("grpcio not installed (pip install 'sibyl[serving]')")

        from sibyl.serving.server import ModelServingServer

        server = ModelServingServer()
        models = server.list_models()
        assert isinstance(models, list)
        health = server.health_check()
        assert isinstance(health, dict)
        assert "status" in health

    def test_serving_client_in_process_mode(self) -> None:
        """Client can connect to server in-process and call list/health."""
        try:
            import grpcio  # noqa: F401
        except ImportError:
            pytest.skip("grpcio not installed (pip install 'sibyl[serving]')")

        from sibyl.serving.client import ModelServingClient
        from sibyl.serving.server import ModelServingServer

        server = ModelServingServer()
        client = ModelServingClient()
        client.connect_to_server(server)
        assert client.connected

        models = client.list_models()
        assert isinstance(models, list)

        health = client.health_check()
        assert isinstance(health, dict)

    def test_config_schema_serving_defaults(self) -> None:
        """SibylConfig.serving has correct defaults."""
        from sibyl.config.schema import ServingConfig, SibylConfig

        cfg = SibylConfig()
        assert isinstance(cfg.serving, ServingConfig)
        assert cfg.serving.enabled is False
        assert cfg.serving.server_address == "localhost:50051"
        assert cfg.serving.timeout_seconds == 5.0
        assert cfg.serving.retry_count == 2
        assert cfg.serving.remote_experts == []


# ---------------------------------------------------------------------------
# 5. Research Registry Consistency
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_research_registry_final11_items() -> None:
    """All 11 Final-11 research items exist, are 'implemented', and reference real files."""
    categories = ["deep_learning", "ensemble", "execution", "llm_signals"]
    found: list[dict] = []
    for cat in categories:
        cat_path = ROOT / "research" / "categories" / f"{cat}.json"
        assert cat_path.exists(), f"Missing category file: {cat}.json"
        data = json.loads(cat_path.read_text())
        # Registry JSON is a dict keyed by item slug, not a list
        items = list(data.values()) if isinstance(data, dict) else data
        for item in items:
            # Both key variants occur in the registry
            session = item.get("implemented_session", "") or item.get("implemented_in_session", "")
            if session == "Final-11":
                found.append(item)
                assert item.get("status") == "implemented", (
                    f"Item '{item.get('title', '?')}' is Final-11 but status={item.get('status')}"
                )
                # Verify code_targets reference real files
                for target in item.get("code_targets", []):
                    file_path = target.get("file", target) if isinstance(target, dict) else target
                    if isinstance(file_path, str) and file_path.endswith(".py"):
                        assert (ROOT / file_path).exists(), (
                            f"code_target '{file_path}' does not exist "
                            f"(item: {item.get('title', '?')})"
                        )

    assert len(found) == 11, (
        f"Expected 11 Final-11 items, found {len(found)}: {[i.get('title', '?') for i in found]}"
    )


# ---------------------------------------------------------------------------
# 6. Functional Smoke Tests (torch-dependent)
# ---------------------------------------------------------------------------


@pytest.mark.integration
@pytest.mark.skipif(not HAS_TORCH, reason="torch required for DL smoke tests")
class TestDLSmoke:
    """Each new DL module can instantiate, fit on tiny data, and predict."""

    def test_ts2vec_pretrain_encode_cycle(self) -> None:
        """TS2Vec: pretrain on random (20, 10, 5) → encode → (20, embed_dim)."""
        from sibyl.learning.temporal_contrastive import TS2VecConfig, TS2VecEncoder

        cfg = TS2VecConfig(embed_dim=32, n_epochs=2, batch_size=8)
        enc = TS2VecEncoder(input_dim=5, config=cfg)
        assert not enc.is_fitted

        X = np.random.randn(20, 10, 5).astype(np.float32)
        losses = enc.pretrain(X, verbose=False)
        assert enc.is_fitted
        assert len(losses) > 0

        embeddings = enc.encode(X)
        assert embeddings.shape == (20, 32)

    def test_transformer_xl_fit_predict(self) -> None:
        """TransformerXL: fit on (100, 30, 10) → predict_single → float in [0,1]."""
        from sibyl.learning.transformer_expert import (
            TransformerXLConfig,
            TransformerXLExpert,
        )

        cfg = TransformerXLConfig(
            lookback=10, d_model=16, n_heads=2, n_layers=1, n_epochs=2, batch_size=16
        )
        model = TransformerXLExpert(input_dim=5, config=cfg)
        assert not model.is_fitted

        X = np.random.randn(60, 10, 5).astype(np.float32)
        y = np.random.randint(0, 2, size=60).astype(np.float32)
        model.fit(X, y)
        assert model.is_fitted

        pred = model.predict_single(X[:1])
        assert isinstance(pred, float)
        assert 0.0 <= pred <= 1.0

    def test_diffusion_fit_predict(self) -> None:
        """Diffusion: fit on (60, 10, 5) → predict_single → float in [0,1]."""
        from sibyl.domains.crypto.diffusion_model import (
            DiffusionConfig,
            DiffusionForecaster,
        )

        cfg = DiffusionConfig(
            lookback=10,
            hidden_dim=16,
            n_gru_layers=1,
            n_diffusion_steps=10,
            n_inference_steps=5,
            n_epochs=2,
            batch_size=16,
        )
        model = DiffusionForecaster(input_dim=5, config=cfg)
        assert not model.is_fitted

        X = np.random.randn(60, 10, 5).astype(np.float32)
        y = np.random.randint(0, 2, size=60).astype(np.float32)
        model.fit(X, y)
        assert model.is_fitted

        pred = model.predict_single(X[:1])
        assert isinstance(pred, float)
        assert 0.0 <= pred <= 1.0

    def test_fincast_fit_predict(self) -> None:
        """FinCast: fit → predict_single → float in [0,1]."""
        from sibyl.domains.crypto.fincast_expert import FinCastConfig, FinCastExpert

        cfg = FinCastConfig(
            lookback=10,
            d_model=16,
            n_layers=1,
            n_heads=2,
            n_epochs=2,
            batch_size=16,
            model_source="local",
        )
        model = FinCastExpert(input_dim=5, config=cfg)
        assert not model.is_fitted

        X = np.random.randn(60, 10, 5).astype(np.float32)
        y = np.random.randint(0, 2, size=60).astype(np.float32)
        model.fit(X, y)
        assert model.is_fitted

        pred = model.predict_single(X[:1])
        assert isinstance(pred, float)
        assert 0.0 <= pred <= 1.0

    def test_gnn_fit_predict(self) -> None:
        """GNN: fit on multi-asset (B, n_assets, lookback, n_features) → predict_single."""
        from sibyl.domains.crypto.gnn_model import GNNConfig, GNNCryptoModel

        cfg = GNNConfig(
            lookback=10,
            n_assets=3,
            hidden_dim=16,
            n_gnn_layers=1,
            n_temporal_layers=1,
            n_epochs=2,
            batch_size=8,
        )
        model = GNNCryptoModel(input_dim=5, config=cfg)
        assert not model.is_fitted

        # (batch, n_assets, lookback, features)
        X = np.random.randn(40, 3, 10, 5).astype(np.float32)
        y = np.random.randint(0, 2, size=40).astype(np.float32)
        model.fit(X, y)
        assert model.is_fitted

        pred = model.predict_single(X[:1])
        assert isinstance(pred, float)
        assert 0.0 <= pred <= 1.0

    def test_multi_task_fit_predict(self) -> None:
        """MultiTask: fit with 2 domains → predict each → floats in [0,1]."""
        from sibyl.learning.multi_task import MultiTaskConfig, MultiTaskModel

        cfg = MultiTaskConfig(shared_dim=16, n_layers=1, n_heads=2, n_epochs=2, batch_size=16)
        model = MultiTaskModel(domain_dims={"crypto": 5, "nfl": 8}, config=cfg)
        assert not model.is_fitted

        domain_data = {
            "crypto": (
                np.random.randn(40, 5).astype(np.float32),
                np.random.randint(0, 2, size=40).astype(np.float32),
            ),
            "nfl": (
                np.random.randn(40, 8).astype(np.float32),
                np.random.randint(0, 2, size=40).astype(np.float32),
            ),
        }
        model.fit(domain_data, verbose=False)
        assert model.is_fitted
        assert set(model.domains) == {"crypto", "nfl"}

        for domain, (X, _) in domain_data.items():
            pred = model.predict_single(domain, X[:1])
            assert isinstance(pred, float)
            assert 0.0 <= pred <= 1.0

        # Shared representation extraction
        rep = model.get_shared_representation("crypto", domain_data["crypto"][0][:1])
        assert isinstance(rep, np.ndarray)
        assert rep.ndim == 2

    def test_ts2vec_save_load_roundtrip(self, tmp_path: Path) -> None:
        """TS2Vec save → load preserves encoder state."""
        from sibyl.learning.temporal_contrastive import TS2VecConfig, TS2VecEncoder

        cfg = TS2VecConfig(embed_dim=16, n_epochs=2, batch_size=8)
        enc = TS2VecEncoder(input_dim=3, config=cfg)
        X = np.random.randn(10, 5, 3).astype(np.float32)
        enc.pretrain(X, verbose=False)

        save_path = str(tmp_path / "ts2vec.pt")
        enc.save(save_path)

        loaded = TS2VecEncoder.load(save_path)
        assert loaded.is_fitted
        assert loaded.embed_dim == 16

        orig_emb = enc.encode(X)
        loaded_emb = loaded.encode(X)
        np.testing.assert_allclose(orig_emb, loaded_emb, atol=1e-5)


# ---------------------------------------------------------------------------
# 7. OCaml Build & Test Verification
# ---------------------------------------------------------------------------


# Timeout stack (one source of truth — #1781/#1784; the 2026-08-10 lesson is
# that these layers drift apart when tuned independently):
#   - each PHASE cap kills its own subprocess (TimeoutExpired fails the test
#     right there), so the outer never needs the SUM of caps — it needs the
#     worst realistic phase mix: steady-state deps ~0s (idempotent; minutes
#     cold), contended build ≤ _DUNE_BUILD_TIMEOUT (measured 2.5× slowdown ×
#     6 min cold build), test on a built tree ~8s (its cap is a hang valve).
#   - the CI job-level timeout-minutes in integration.yml must exceed this
#     outer plus the rest of the shard, or the runner kills the job with no
#     pytest report at all — keep them in sync when tuning.
_OPAM_DEPS_TIMEOUT = 900
_DUNE_BUILD_TIMEOUT = 1200
_DUNE_TEST_TIMEOUT = 300
_OUTER_TIMEOUT = _DUNE_BUILD_TIMEOUT + _DUNE_TEST_TIMEOUT + 180


@pytest.mark.integration
@pytest.mark.timeout(_OUTER_TIMEOUT)
def test_ocaml_exotic_combinator_build_and_test() -> None:
    """OCaml: dune build + test pass; exotic/combinator tests included."""
    ocaml_dir = ROOT / "ocaml"
    if not ocaml_dir.exists():
        pytest.skip("ocaml/ directory not found")

    if not shutil.which("opam"):
        pytest.skip("opam not installed")

    # Use opam exec to ensure OCaml environment is available.
    # Subprocess timeout history: 180→420s for the 8-runner gmk pool's
    # per-runner OPAMTMP dirs (cold-cache `dune build` on the full 88-lib
    # tree takes 4-6 min unloaded); 420→1200s after the 2026-08-10 Nightly
    # red — the Monday 02:30 tournament-round timers (a ~10h LambdaRank
    # training on the same 16-core box) slowed every CI job ~2.5× and the
    # build alone blew 420s. Policy: worst measured wall clock × margin —
    # 360s × 2.5 contention = 900s point estimate, ×1.33 → 1200s (a timeout
    # tuned to the exact worst case flakes on any variance). TimeoutExpired
    # is deliberately NOT retried below — only ETXTBSY is.
    def _opam_run(
        args: list[str], timeout: int = _DUNE_BUILD_TIMEOUT, **kwargs: object
    ) -> subprocess.CompletedProcess:
        # Retry on ETXTBSY ("Text file busy"). The integration job uses
        # the SHARED default opam root (~/.opam/<switch>/), unlike the
        # dedicated `ocaml` workflow which partitions OPAMROOT per
        # runner. When the gmk 8-runner pool has another job (or the
        # opam-maintenance timer) momentarily holding ocamlc.opt open
        # for write, a concurrent `dune build` exec hits:
        #   execve(/home/sibyl/.opam/5.1.0/bin/ocamlc.opt): Text file busy
        # ETXTBSY is transient by definition — it clears the instant the
        # writer closes the file — so a short backoff-retry is the
        # correct handling, not a mask. Happy path is unaffected (one
        # attempt, no sleep). See task #25 / the gmk-runner-pool memory.
        last: subprocess.CompletedProcess | None = None
        for attempt in range(4):
            last = subprocess.run(
                ["opam", "exec", "--"] + args,
                cwd=str(ocaml_dir),
                capture_output=True,
                text=True,
                timeout=timeout,
                **kwargs,
            )
            if last.returncode == 0 or "Text file busy" not in (last.stderr or ""):
                return last
            # 2s, 4s, 8s backoff (skip sleep after the final attempt)
            if attempt < 3:
                time.sleep(2 * (2**attempt))
        assert last is not None
        return last

    # Ensure OCaml deps are present in this job's SHARED opam switch before
    # building. domainslib (added with D3's parallel calibration) is a new lib
    # dependency; unlike the dedicated `ocaml` workflow (which installs deps via
    # `opam install . --deps-only` on a per-runner OPAMROOT), this shared-root
    # job never installed deps, so a newly-added lib must be installed here too.
    # Idempotent — opam skips already-installed packages, so steady-state cost
    # is ~0.
    deps = subprocess.run(
        ["opam", "install", ".", "--deps-only", "--yes"],
        cwd=str(ocaml_dir),
        capture_output=True,
        text=True,
        timeout=_OPAM_DEPS_TIMEOUT,
    )
    assert deps.returncode == 0, f"opam install --deps-only failed:\n{deps.stderr}"

    # Build
    result = _opam_run(["dune", "build"])
    assert result.returncode == 0, f"dune build failed:\n{result.stderr}"

    # Run full test suite (dune test runs all registered test executables).
    # Hang valve, not a budget — ~8s on a built tree.
    result = _opam_run(["dune", "test", "--force"], timeout=_DUNE_TEST_TIMEOUT)
    assert result.returncode == 0, f"dune test failed:\n{result.stderr}\n{result.stdout}"

    # Verify test files exist and are non-trivial
    for test_file in ["test/test_combinator.ml", "test/test_exotic.ml"]:
        p = ocaml_dir / test_file
        assert p.exists()
        lines = p.read_text().splitlines()
        assert len(lines) >= 100, f"{test_file}: only {len(lines)} lines"


# ---------------------------------------------------------------------------
# 8. Deploy File Verification
# ---------------------------------------------------------------------------


@pytest.mark.integration
def test_systemd_service_file() -> None:
    """sibyl-model-server.service was removed 2026-06-04 (dead crash-loop scaffold)."""
    service = ROOT / "deploy" / "systemd" / "sibyl-model-server.service"
    assert not service.exists(), "Unit removed; do not re-add without __main__ + protoc codegen"
