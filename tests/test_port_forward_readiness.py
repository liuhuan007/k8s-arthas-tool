"""_start_port_forward must not mistake a foreign listener for its own kubectl.

Scenario reproduced from a real incident: another process (a different cluster's
kubectl port-forward) already listens on the allocated local port. Our kubectl
exits immediately with "bind: address already in use", the TCP readiness probe
connects to the foreign listener and reports success, and every later Arthas
command is silently executed against the wrong Pod.
"""
import socket
import subprocess
import types

from backend.core.connection import ArthasConnection


def _target():
    return types.SimpleNamespace(namespace="ns", pod_name="pod-1", arthas_http_port=8563)


def test_start_port_forward_fails_when_kubectl_exited_even_if_port_accepts(monkeypatch):
    holdout = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holdout.bind(("127.0.0.1", 41300))
    holdout.listen(1)

    exited = subprocess.run(["python", "-c", "import sys; sys.exit(1)"])
    assert exited.returncode == 1

    executor = types.SimpleNamespace(
        start_port_forward=lambda *a, **k: types.SimpleNamespace(
            pid=424242, returncode=exited.returncode, poll=lambda: exited.returncode,
            terminate=lambda: None, kill=lambda: None, wait=lambda timeout=None: exited.returncode,
        )
    )
    conn = ArthasConnection(executor, _target())
    monkeypatch.setattr(ArthasConnection, "_alloc_port", classmethod(lambda cls: 41300))
    monkeypatch.setattr(ArthasConnection, "_release_port", classmethod(lambda cls, p: None))

    try:
        ok, msg = conn._start_port_forward()
    finally:
        holdout.close()

    assert ok is False, "port-forward reported ready although our kubectl already exited"
    assert "exited" in msg or "退出" in msg, msg
    assert conn._pf_proc is None, "dead kubectl handle must not be kept"


def test_start_port_forward_succeeds_when_kubectl_alive_and_port_accepts(monkeypatch):
    holdout = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    holdout.bind(("127.0.0.1", 41301))
    holdout.listen(1)

    proc = subprocess.Popen(
        ["python", "-c", "import time; time.sleep(30)"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    executor = types.SimpleNamespace(start_port_forward=lambda *a, **k: proc)
    conn = ArthasConnection(executor, _target())
    monkeypatch.setattr(ArthasConnection, "_alloc_port", classmethod(lambda cls: 41301))
    monkeypatch.setattr(ArthasConnection, "_release_port", classmethod(lambda cls, p: None))

    try:
        ok, msg = conn._start_port_forward()
    finally:
        holdout.close()
        proc.kill()
        proc.wait(timeout=5)

    assert ok is True, msg
