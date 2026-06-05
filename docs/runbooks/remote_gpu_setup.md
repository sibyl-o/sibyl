# Remote GPU Worker Setup (RTX 4090 via WSL2)

Expose a Windows desktop's RTX 4090 as a remote compute worker for Sibyl's
gRPC inference serving and SSH-based training dispatch.

## Architecture

```
Linux Laptop (AMD 780M)  ──┐
                            ├── gRPC :50051 ──→  WSL2 (RTX 4090)
Linux Mini PC (CPU-only)  ──┘        SSH :22 ──→  inference + training
```

- **Phase 1**: gRPC model serving (zero code changes — existing serving layer)
- **Phase 2**: SSH training dispatch (supervisor retrainer with `RemoteTrainingConfig`)

## Prerequisites

- Windows 11 22H2+ (WSL2 mirrored networking + systemd support)
- NVIDIA RTX 4090 with driver 535+ installed on **Windows host**
- LAN connectivity between all machines
- SSH public keys from Linux machines

---

## 1. WSL2 Installation

```powershell
# PowerShell (Admin)
wsl --install -d Ubuntu-24.04
wsl --set-default-version 2
```

Create `%USERPROFILE%\.wslconfig`:

```ini
[wsl2]
memory=24GB
swap=8GB
networkingMode=mirrored
localhostForwarding=true
```

Restart: `wsl --shutdown && wsl`

## 2. Enable systemd

Inside WSL2, edit `/etc/wsl.conf`:

```ini
[boot]
systemd=true
```

Restart: `wsl --shutdown && wsl`

## 3. CUDA Toolkit

**Do NOT install NVIDIA drivers inside WSL2.** The Windows host driver provides
GPU access via `/usr/lib/wsl/lib/libcuda.so`.

```bash
wget https://developer.download.nvidia.com/compute/cuda/repos/wsl-ubuntu/x86_64/cuda-keyring_1.1-1_all.deb
sudo dpkg -i cuda-keyring_1.1-1_all.deb
sudo apt update
sudo apt install cuda-toolkit-12-6

# Add to ~/.bashrc
export PATH=/usr/local/cuda/bin:$PATH
export LD_LIBRARY_PATH=/usr/local/cuda/lib64:$LD_LIBRARY_PATH

# Verify
nvidia-smi       # Should show RTX 4090
nvcc --version   # Should show CUDA 12.6
```

## 4. Python Environment

```bash
curl -LsSf https://astral.sh/uv/install.sh | sh
source ~/.bashrc

git clone <sibyl-repo-url> ~/sibyl
cd ~/sibyl

# Install with serving + DL extras
uv sync --extra serving --extra deep --extra crypto-ml

# Override PyTorch with CUDA build (pyproject.toml defaults to ROCm)
uv pip install torch torchvision --index-url https://download.pytorch.org/whl/cu124

# Verify
uv run python -c "import torch; print(torch.cuda.is_available()); print(torch.cuda.get_device_name(0))"
# Expected: True, NVIDIA GeForce RTX 4090
```

## 5. SSH Server

```bash
sudo apt install openssh-server
sudo systemctl enable ssh
sudo systemctl start ssh

# Harden
sudo sed -i 's/#PasswordAuthentication yes/PasswordAuthentication no/' /etc/ssh/sshd_config
sudo sed -i 's/#PubkeyAuthentication yes/PubkeyAuthentication yes/' /etc/ssh/sshd_config
sudo systemctl restart ssh
```

Copy keys from Linux machines:

```bash
# On Linux laptop
ssh-copy-id dro@<windows-pc-lan-ip>

# On Linux mini PC
ssh-copy-id dro@<windows-pc-lan-ip>
```

## 6. Windows Firewall

```powershell
# PowerShell (Admin)
New-NetFirewallRule -DisplayName "Sibyl gRPC (50051)" -Direction Inbound -Protocol TCP -LocalPort 50051 -Action Allow
New-NetFirewallRule -DisplayName "Sibyl SSH (22)" -Direction Inbound -Protocol TCP -LocalPort 22 -Action Allow
```

With mirrored networking, WSL2 ports are directly accessible on the host LAN IP.

## 7. Copy Model Artifacts

```bash
# From Linux laptop
rsync -az models/ dro@<windows-pc-lan-ip>:~/sibyl/models/
```

## 8. Start gRPC Model Server

```bash
cd ~/sibyl
SIBYL_DEVICE=cuda uv run python -m sibyl.serving.server --model-dir models/ --port 50051
```

Verify from Linux:

```bash
uv run python -c "
from sibyl.serving.client import ModelServingClient
c = ModelServingClient('<windows-pc-ip>:50051')
c.connect()
print('Health:', c.health_check())
print('Models:', c.list_models())
"
```

## 9. Auto-Start (Optional)

> **Deferred-scaffold note (2026-06-04):** `sibyl.serving` is currently an
> incomplete scaffold — `server.py` has no `__main__` entrypoint and the
> `proto/` stubs are not generated, so `python -m sibyl.serving.server` will not
> run yet. The committed system-scope `deploy/systemd/sibyl-model-server.service`
> was removed as a dead no-op. The unit below is a forward-looking template;
> it becomes usable only once the serving path is completed (entrypoint +
> `grpc_tools.protoc` codegen). See `src/sibyl/serving/__init__.py` for status.
> This path is NOT deferred by ADR-005 (which defers PPO RL + deep-hedger NN
> training only).

Create `~/.config/systemd/user/sibyl-model-server.service` in WSL2:

```ini
[Unit]
Description=Sibyl gRPC Model Server (RTX 4090)
After=network-online.target

[Service]
Type=simple
WorkingDirectory=/home/dro/sibyl
Environment=SIBYL_DEVICE=cuda
ExecStart=/home/dro/.local/bin/uv run python -m sibyl.serving.server --model-dir models/ --port 50051
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable sibyl-model-server
systemctl --user start sibyl-model-server
```

Auto-start WSL2 on Windows boot:

```powershell
# PowerShell (Admin)
$action = New-ScheduledTaskAction -Execute "wsl.exe" -Argument "-d Ubuntu-24.04 -- systemctl --user start sibyl-model-server"
$trigger = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName "Sibyl GPU Worker" -Action $action -Trigger $trigger -RunLevel Highest
```

## 10. Configure Linux Consumer (Phase 1 — Inference)

On each Linux machine, add to the trader TOML config:

```toml
[serving]
enabled = true
server_address = "<windows-pc-lan-ip>:50051"
timeout_seconds = 5.0
retry_count = 2
remote_experts = ["tft", "mamba", "kan", "patch_tst", "chronos_lite", "itransformer", "wavenet"]
```

The `ModelServingClient` returns `None` on connection failure — trading continues
with local models.

## 11. Configure Remote Training (Phase 2)

On the mini PC (or laptop), edit `configs/supervisor.toml`:

```toml
[supervisor.remote_training]
enabled = true
host = "<windows-pc-lan-ip>"
port = 22
user = "dro"
# key_path = ""  # default ~/.ssh/id_ed25519
remote_project_dir = "~/sibyl"
sync_data = true
train_timeout = 7200
```

DB-dependent domains (NFL, MLB, NHL) always train locally regardless of this setting.

---

## Troubleshooting

| Issue | Fix |
|-------|-----|
| `nvidia-smi` fails in WSL2 | Update Windows NVIDIA driver to 535+. Do NOT install linux nvidia drivers in WSL2 |
| Port not reachable from LAN | Check `networkingMode=mirrored` in `.wslconfig`. Check Windows Firewall |
| `torch.cuda.is_available()` returns False | Verify CUDA toolkit, check `LD_LIBRARY_PATH`, reinstall torch with cu124 index |
| SSH connection refused | `sudo systemctl status ssh`. Check firewall rules |
| rsync slow on first run | Normal (~67MB). Subsequent syncs are incremental (seconds) |
| Training OOM (24GB VRAM) | Reduce batch size. Current DL models use <4GB |
| WSL2 doesn't start on boot | Add Windows scheduled task (see auto-start section) |

## Performance Expectations

| Task | 780M (ROCm) | 4090 (CUDA) | Speedup |
|------|-------------|-------------|---------|
| Crypto XGBoost train | ~2 min (CPU) | ~2 min (CPU) | 1x |
| TFT expert train | ~15 min | ~1 min | ~15x |
| Mamba expert train | ~12 min | ~45 sec | ~16x |
| KAN expert train | ~8 min | ~30 sec | ~16x |
| WaveNet expert train | ~10 min | ~40 sec | ~15x |
| Full DL ensemble (7 experts) | ~70 min | ~5 min | ~14x |
| Inference (single expert) | ~50ms | ~5ms | ~10x |

XGBoost is CPU-bound (no ROCm/CUDA GPU support on AMD). The 4090 won't help
for XGBoost, but PyTorch DL experts see 10-16x speedups.
