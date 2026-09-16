"""RPC transport regressions with real subprocesses, independent of R/OCaml installs."""

from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

from sibyl.ipc import r_bridge
from sibyl.ocaml.kernel import DxKernel, KernelError


@pytest.fixture(params=["r", "dx"])
def rpc_client(request, tmp_path: Path, monkeypatch):
    """Use the production client against a controllable line-oriented worker."""
    worker = tmp_path / "worker.py"
    worker.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys, time\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    mode = req['params'].get('mode')\n"
        "    response = {'id': req['id'], 'result': {'method': req['method'], 'pid': os.getpid()}}\n"
        "    if mode == 'wrong_id':\n"
        "        response['id'] = req['id'] + 100\n"
        "    elif mode == 'error':\n"
        "        response = {'id': req['id'], 'error': 'bad parameters'}\n"
        "    if mode in ('partial', 'banner'):\n"
        "        sys.stdout.write('{' if mode == 'partial' else '- renv activating\\n')\n"
        "        sys.stdout.flush()\n"
        "        time.sleep(1.0)\n"
        "    if mode == 'banner_ok':\n"
        "        print('- renv activating', flush=True)\n"
        "    payload = json.dumps(response)\n"
        "    print(payload[1:] if mode == 'partial' else payload, flush=True)\n"
    )
    worker.chmod(0o700)
    monkeypatch.delenv("SIBYL_DX_KERNEL_SOCK", raising=False)
    if request.param == "r":
        monkeypatch.setattr(r_bridge, "rscript_path", lambda: sys.executable)
        monkeypatch.setattr(r_bridge, "_repo_root", lambda: tmp_path)
        monkeypatch.setattr(r_bridge, "_WORKER_REL", Path("worker.py"))
        client = r_bridge.RBridge(vanilla=False, restart_limit=1)
        error = r_bridge.RWorkerError
    else:
        client = DxKernel(binary=worker, restart_limit=1)
        error = KernelError
    try:
        yield request.param, client, error
    finally:
        client.close()


def test_partial_line_timeout_kills_worker_and_next_request_recovers(rpc_client):
    _, client, error = rpc_client
    original = client.request("ping")
    worker = client._proc

    started = time.monotonic()
    with pytest.raises(error, match="timed out"):
        client.request("slow", {"mode": "partial"}, timeout=0.1)
    assert time.monotonic() - started < 0.75
    assert worker.poll() is not None

    recovered = client.request("after_timeout")
    assert recovered["method"] == "after_timeout"
    assert recovered["pid"] != original["pid"]


def test_response_id_must_match_pending_request(rpc_client):
    _, client, error = rpc_client
    original = client.request("ping")

    with pytest.raises(error, match="response id"):
        client.request("mismatched", {"mode": "wrong_id"})

    recovered = client.request("after_mismatch")
    assert recovered["method"] == "after_mismatch"
    assert recovered["pid"] != original["pid"]


def test_matching_handler_error_preserves_healthy_worker(rpc_client):
    _, client, error = rpc_client
    original = client.request("ping")

    with pytest.raises(error, match="bad parameters"):
        client.request("invalid", {"mode": "error"})

    assert client.request("after_error")["pid"] == original["pid"]


def test_r_preamble_is_within_same_response_deadline(rpc_client):
    kind, client, error = rpc_client
    if kind != "r":
        pytest.skip("Only the R worker permits a startup banner")
    original = client.request("ping")

    started = time.monotonic()
    with pytest.raises(error, match="timed out"):
        client.request("slow_banner", {"mode": "banner"}, timeout=0.1)
    assert time.monotonic() - started < 0.75
    assert client.request("after_banner")["pid"] != original["pid"]


def test_r_preamble_and_response_can_arrive_in_one_read(rpc_client):
    kind, client, _ = rpc_client
    if kind != "r":
        pytest.skip("Only the R worker permits a startup banner")
    assert client.request("banner_ok", {"mode": "banner_ok"})["method"] == "banner_ok"
