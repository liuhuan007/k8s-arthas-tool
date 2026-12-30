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
import sys

import pytest
from unittest.mock import Mock

from backend.core.kubectl import KubectlExecutor

from backend.core.connection import ArthasConnection


def _target():
    return types.SimpleNamespace(namespace="ns", pod_name="pod-1", arthas_http_port=8563)


@pytest.fixture
def forward(monkeypatch):
    proc = Mock()
    conn = ArthasConnection(types.SimpleNamespace(start_port_forward=proc), _target())
    monkeypatch.setattr(conn, "_release_port", Mock())
    try:
        yield conn, proc
    finally:
        conn._drop_transport()


@pytest.mark.parametrize("mode", ["exited", "no_pipe", "wrong_address", "wrong_remote", "wrong_port", "spawn"])
def test_foreign_listener_never_counts_as_ready(forward, mode):
    conn, start = forward
    with socket.socket() as foreign:
        foreign.bind(("127.0.0.1", 0))
        foreign.listen()
        port = foreign.getsockname()[1]
        conn._alloc_port = lambda: port
        if mode == "spawn":
            start.side_effect = FileNotFoundError()
        else:
            line = {
                "wrong_address": f"Forwarding from [::1]:{port} -> 8563",
                "wrong_remote": f"Forwarding from 127.0.0.1:{port} -> 8564",
                "wrong_port": f"Forwarding from 127.0.0.1:{port + 1} -> 8563",
            }.get(mode, "")
            script = "import time; print(" + repr(line) + ",flush=True)"
            if mode == "no_pipe":
                script += "; time.sleep(30)"
            proc = subprocess.Popen([sys.executable, "-c", script],
                                    stdout=subprocess.DEVNULL if mode == "no_pipe" else subprocess.PIPE)
            if mode == "exited":
                proc.wait(timeout=5)
            start.return_value = proc
        assert not conn._start_port_forward()[0]
        assert conn._pf_proc is None and conn.local_port == 0
        conn._release_port.assert_called_once_with(port)
        foreign.setblocking(False)
        with pytest.raises(BlockingIOError):
            foreign.accept()
        if mode != "spawn":
            assert proc.poll() is not None


def test_exact_forward_and_continuous_output(forward, tmp_path):
    conn, start = forward
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    conn._alloc_port = lambda: port
    done = tmp_path / "drained"
    script = """
import socket, sys, pathlib
s = socket.socket()
s.bind(('127.0.0.1',int(sys.argv[1])))
s.listen()
print('Forwarding from 127.0.0.1:' + sys.argv[1] + ' -> 8563', flush=True)
s.accept()[0].close()
print('Handling connection' * 20000, flush=True)
pathlib.Path(sys.argv[2]).touch()
# Keep the listener alive through the final poll, as kubectl does.
sys.stdin.read(1)
"""
    proc = subprocess.Popen([sys.executable, "-c", script, str(port), str(done)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    start.return_value = proc
    try:
        assert conn._start_port_forward()[0]
    finally:
        proc.stdin.close()
    assert proc.wait(timeout=5) == 0
    assert done.exists()


def test_kubectl_requests_only_ipv4_loopback(monkeypatch):
    popen = Mock()
    monkeypatch.setattr(subprocess, "Popen", popen)
    KubectlExecutor("", "qa").start_port_forward("ns", "target", 12345, 8563)
    args = popen.call_args
    assert args.args[0][-5:] == ["port-forward", "--address", "127.0.0.1", "target", "12345:8563"]
    assert args.kwargs["stdout"] == subprocess.PIPE
