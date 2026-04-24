# JupyterHub first-run runbook (GMK)

This runbook brings up [The Littlest JupyterHub](https://tljh.jupyter.org/)
(TLJH) on the GMK mini-PC for single-user research. Access is Tailscale-only
on port 443.

## Why TLJH (not Zero-to-JupyterHub-k8s)

- Single user (the operator). No need for k8s, helm, or namespaces.
- Runs on bare systemd + an embedded Traefik reverse proxy (installed by TLJH).
- Conda-based user environment -- aligns with Sibyl's existing tooling.
- Single-node lifecycle is fully managed by `jupyterhub.service`.

## Prerequisites

1. **Host**: GMK mini-PC running Ubuntu (20.04+ or 22.04+), accessible over
   Tailscale as `<gmk-tailscale-ip>`.
2. **Sibyl checkout**: `/home/sibyl/sibyl/` populated (this is what
   `install_env.sh` does an editable install against).
3. **Data + models on disk**: `/home/sibyl/sibyl/data/` and
   `/home/sibyl/sibyl/models/` readable by the JupyterHub-spawned user.
   TLJH spawns notebook servers as system users, so the `sibyl` admin user
   must have read permissions (it already owns these paths in the normal
   deployment).
4. **Ollama**: already running and listening on `localhost:11434`
   (see `deploy/docker-compose.ollama.yml`).
5. **Tailscale**: GMK is on the tailnet and reachable by the operator.
6. **Firewall (ufw)**: the GMK currently only exposes SSH. JupyterHub will
   need 443 opened ON THE TAILSCALE INTERFACE ONLY.

## Step 1 -- Install TLJH

SSH to the GMK, clone/pull Sibyl to `/home/sibyl/sibyl`, then run:

```bash
cd /home/sibyl/sibyl
sudo bash deploy/jupyter/tljh_bootstrap.sh
```

This will:

- `apt install` prerequisites (python3, curl, git).
- Download `https://tljh.jupyter.org/bootstrap.py`.
- Run it as root with `--admin sibyl`.
- Install `/opt/tljh/hub` (the Hub venv) and `/opt/tljh/user` (the shared
  user conda env).
- Install and enable `jupyterhub.service` and `traefik.service`.

Expected wall time: 5-15 minutes (conda solves are slow). The script is
idempotent -- re-running with `/opt/tljh/` already present is a no-op.

Verify:

```bash
systemctl is-active jupyterhub.service traefik.service
journalctl -u jupyterhub.service -n 50 --no-pager
```

## Step 2 -- Firewall + Tailscale ACL

Open port 443 on the Tailscale interface only. Do NOT open it on the WAN
interface -- Tailscale is the sole ingress.

```bash
# Replace tailscale0 with whatever `ip link` shows for your Tailscale iface.
sudo ufw allow in on tailscale0 to any port 443 proto tcp
sudo ufw reload
sudo ufw status verbose
```

Confirm your Tailscale ACL (`https://login.tailscale.com/admin/acls`) lets
your client device reach the GMK on port 443. A minimal grant looks like:

```hcl
{
  "acls": [
    { "action": "accept", "src": ["<operator-device>"], "dst": ["<gmk-host>:443"] }
  ]
}
```

## Step 3 -- First login (set admin password)

Browse to:

```
https://<gmk-tailscale-ip>/hub/
```

You will see a TLS warning -- TLJH ships a self-signed cert out of the box.
Two options for fixing it:

- **Recommended**: `sudo tailscale cert <gmk-hostname>.<tailnet>.ts.net`
  produces a LetsEncrypt cert signed via Tailscale's ACME relay. Point TLJH
  or a fronting Caddy/Traefik at those cert/key files.
- **Acceptable for research**: accept the self-signed cert in your browser.
  Tailscale already authenticates the transport; the TLS warning is cosmetic.

Log in as **`sibyl`**. TLJH's first-login flow will prompt you to set the
password for the admin user -- write it down in the operator password
manager. This password gates `/hub/admin` and all single-user spawns.

## Step 4 -- Install the Sibyl research environment

Back on the GMK shell:

```bash
sudo bash deploy/jupyter/install_env.sh
```

This runs:

- `conda env update --prefix /opt/tljh/user --file deploy/jupyter/research_env.yml`
  (numpy/pandas/polars/duckdb/pyarrow/plotly/matplotlib/seaborn/shap/mlflow-skinny/psycopg2-binary/httpx/lightgbm/xgboost + jupyter-ai).
- `pip install --no-deps -e /home/sibyl/sibyl` so `import sibyl` resolves
  to the live checkout.
- `tljh-config set user_environment.extra_user_env.OLLAMA_HOST http://localhost:11434`
  so `jupyter-ai` can reach the local model server.
- `systemctl restart jupyterhub.service`.

Expected wall time: 10-30 minutes (conda solves again).

Verify:

```bash
sudo -u sibyl /opt/tljh/user/bin/python -c \
  "import sibyl, polars, duckdb, lightgbm, httpx; print(sibyl.__file__)"
```

## Step 5 -- Open the sample notebook

In JupyterLab (refresh `https://<gmk-tailscale-ip>/user/sibyl/lab`), open:

```
deploy/jupyter/sample_notebooks/01_sibyl_overview.ipynb
```

The notebook walks through:

1. `import sibyl` -- verify editable install works.
2. Read a parquet from `/home/sibyl/sibyl/data/lob/` via polars.
3. `psycopg2.connect(...)` against the local Postgres (reads
   `DB_HOST/DB_PORT/DB_NAME/DB_USER/DB_PASSWORD` from the `sibyl` user's
   `.env` or falls back to defaults).
4. Plot with plotly.
5. POST to `http://localhost:11434/api/chat` and print the streamed
   response from Ollama.

## Sanity checks

- `systemctl status jupyterhub.service traefik.service`
- `curl -kI https://localhost/hub/` on the GMK -- should return 302 to login.
- `sudo ls -l /home/sibyl/sibyl/{data,models}` -- confirm `sibyl` can read.
- `ss -tlnp | grep -E ':(443|11434|5433)\b'` -- proxy on 443, Ollama on 11434,
  Postgres on 5433 (matches docker-compose).
- `ufw status verbose` -- 443/tcp allowed on tailscale0 only.

## Upgrade / rollback

Upgrade TLJH:

```bash
sudo /opt/tljh/hub/bin/pip install --upgrade the-littlest-jupyterhub
sudo systemctl restart jupyterhub.service
```

Refresh the research env:

```bash
# Edit deploy/jupyter/research_env.yml, commit, pull on GMK, then:
sudo bash deploy/jupyter/install_env.sh
```

Rollback (nuclear): `sudo rm -rf /opt/tljh/ /etc/systemd/system/jupyterhub.service
/etc/systemd/system/traefik.service && sudo systemctl daemon-reload` and re-run
the bootstrap. The user home dirs under `/home/jupyter-*` contain notebook
work -- back them up first.

## Gotchas

- **Port 443**: TLJH's built-in Traefik binds 443 directly. If anything else
  on the GMK (Caddy, nginx, etc.) is already on 443, TLJH will fail to start.
  Check with `sudo ss -tlnp | grep :443` first.
- **Conda solves are slow**: 10-30 min for first install is normal.
- **`jupyter-ai` + Ollama**: the JupyterLab chat sidebar needs the Ollama
  model pulled (`ollama pull llama3.1` or whatever is in the Ollama
  compose) before it answers. It will silently fail otherwise.
- **Self-signed TLS**: operators on iOS/iPadOS sometimes can't accept a
  self-signed cert cleanly. Use `tailscale cert` if that blocks you.
- **Postgres auth**: the notebook reads `~sibyl/.env`. If the file doesn't
  exist, populate `DB_HOST=127.0.0.1 DB_PORT=5433 DB_NAME=sibyl DB_USER=sibyl
  DB_PASSWORD=<pw>` before running the notebook cells.
