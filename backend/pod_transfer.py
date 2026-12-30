"""Binary-safe Pod downloads shared by monitoring and diagnostics."""
import base64
import os
from pathlib import Path
import subprocess
import tempfile
import threading


def _decode(source, target):
    pending = b""
    ended = False
    for chunk in iter(lambda: source.read(64 * 1024), b""):
        block = pending + b"".join(chunk.split())
        if ended and block:
            raise ValueError("base64 trailing data")
        count = len(block) // 4 * 4
        pending = block[count:]
        if count:
            target.write(base64.b64decode(block[:count], validate=True))
            ended = block[count - 1] == ord("=")
    if pending:
        raise ValueError("incomplete base64")


def _from_base64(command, path, errors):
    with path.open("xb") as target, subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=errors
    ) as process:
        timer = threading.Timer(120, process.kill)
        timer.daemon = True
        timer.start()
        try:
            _decode(process.stdout, target)
            return process.wait()
        finally:
            timer.cancel()
            if process.poll() is None:
                process.kill()


def download_from_pod(base, namespace, pod, container, remote, local):
    """Keep the previous file intact unless one complete transfer succeeds."""
    if not pod or not remote or not local:
        return -1, "", "Pod 或下载路径为空"
    destination = Path(local)
    flags = ["-c", container] if container else []
    execute = base + ["-n", namespace, "exec", pod] + flags + ["--"]
    failures = []
    try:
        with tempfile.TemporaryDirectory(dir=destination.parent, prefix=".pod-") as folder:
            for method in ("cp", "cat", "base64"):
                path = Path(folder) / method
                try:
                    with tempfile.TemporaryFile(dir=folder) as errors:
                        if method == "cp":
                            # A Windows drive colon looks like another Pod spec to kubectl.
                            output = os.path.relpath(path) if os.name == "nt" else str(path)
                            cmd = base + ["cp", f"{pod}:{remote}", output, "-n", namespace] + flags
                            code = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=errors, timeout=120).returncode
                        elif method == "cat":
                            with path.open("xb") as out:
                                code = subprocess.run(execute + ["cat", remote], stdout=out,
                                                      stderr=errors, timeout=120).returncode
                        else:
                            code = _from_base64(execute + ["base64", remote], path, errors)
                        if code == 0 and not path.is_symlink() and path.is_file() and path.stat().st_size:
                            path.replace(destination)
                            return 0, "", ""
                        errors.seek(0)
                        detail = errors.read(512).decode("utf-8", errors="replace").strip()
                        failures.append(f"{method}: {detail or 'empty or incomplete transfer'}")
                except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
                    failures.append(f"{method}: {exc}")
    except OSError as exc:
        failures.append(str(exc))
    return -1, "", "所有下载方式均失败\n" + "\n".join(failures)
