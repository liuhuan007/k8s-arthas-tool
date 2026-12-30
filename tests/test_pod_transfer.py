"""Both kubectl adapters must preserve binary data and isolate partial downloads."""
import sys

import pytest

from backend.core.kubectl import KubectlExecutor
from backend.pod_monitor import KubectlRunner


@pytest.mark.parametrize("adapter,base", [(KubectlExecutor, "_base_cmd"), (KubectlRunner, "_base")])
@pytest.mark.parametrize("mode", ["cp", "cat", "base64", "bad", "partial"])
def test_binary_fallback_is_atomic(adapter, base, mode, tmp_path, monkeypatch):
    runner = adapter("", "qa")
    destination = tmp_path / "existing.bin"
    destination.write_bytes(b"keep")
    remote = "/tmp/my team's dump.bin"
    script = """
import base64, sys
from pathlib import Path
mode, remote, *args = sys.argv[1:]
assert args[args.index('-c')+1] == 'app' and args[args.index('-n')+1] == 'orders'
data = bytes(range(256)) * 4097
if args[0] == 'cp':
    assert args[1] == 'pod:' + remote
    Path(args[2]).write_bytes(data if mode == 'cp' else b'partial')
    sys.exit(0 if mode == 'cp' else 1)
command, filename = args[args.index('--')+1:]
assert filename == remote
if command == 'cat':
    sys.stdout.buffer.write(data if mode == 'cat' else b'truncated')
    sys.exit(0 if mode == 'cat' else 1)
assert command == 'base64'
encoded = base64.b64encode(data)
if mode == 'bad':
    encoded += b'!!'
sys.stdout.buffer.write(b'\\r\\n'.join(encoded[i:i+73] for i in range(0,len(encoded),73)))
sys.exit(1 if mode == 'partial' else 0)
"""
    monkeypatch.setattr(runner, base, lambda: [sys.executable, "-c", script, mode, remote])
    rc, _, error = runner.cp_from_pod("orders", "pod", "app", remote, str(destination))
    if mode in ("partial", "bad"):
        assert rc != 0 and error
        assert destination.read_bytes() == b"keep"
    else:
        assert rc == 0, error
        assert destination.read_bytes() == bytes(range(256)) * 4097
    assert list(tmp_path.iterdir()) == [destination]
