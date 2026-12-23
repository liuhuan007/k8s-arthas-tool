"""供应链契约：镜像构建必须使用钉死版本的锁文件，kubectl 不得浮动到 stable。"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCKERFILE = ROOT / "Dockerfile"
LOCK = ROOT / "requirements-lock.txt"
REQS = ROOT / "requirements.txt"


def _dep_name(line: str) -> str:
    return re.split(r"[=<>!~ ]", line, maxsplit=1)[0].lower()


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def test_lockfile_exists_and_pins_every_direct_dependency():
    assert LOCK.exists(), "requirements-lock.txt must exist for reproducible image builds"
    lock_lines = [line.strip() for line in _read(LOCK).splitlines() if line.strip() and not line.startswith("#")]
    pinned = {_dep_name(line) for line in lock_lines if "==" in line}
    unpinned = [line for line in lock_lines if "==" not in line]
    assert not unpinned, f"lockfile entries must be exact pins (==): {unpinned}"

    declared = []
    for line in _read(REQS).splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            declared.append(_dep_name(line))
    missing = [d for d in declared if d not in pinned]
    assert not missing, f"declared deps missing from lockfile: {missing}"


def test_dockerfile_installs_from_the_lockfile_not_the_loose_requirements():
    dockerfile = _read(DOCKERFILE)
    assert "requirements-lock.txt" in dockerfile, "image build must copy the lockfile"
    install_lines = [line for line in dockerfile.splitlines() if "pip install" in line]
    assert install_lines, "expected a pip install step"
    for line in install_lines:
        assert "requirements.txt" not in line or "requirements-lock.txt" in line, (
            f"pip install must use the lockfile, found: {line.strip()}"
        )


def test_kubectl_is_pinned_to_an_explicit_version_not_stable():
    dockerfile = _read(DOCKERFILE)
    assert "release/stable.txt" not in dockerfile, "kubectl must not float to the latest stable"
    assert re.search(r"^ARG\s+KUBECTL_VERSION=v\d+\.\d+\.\d+\s*$", dockerfile, re.M), (
        "KUBECTL_VERSION build arg must default to an explicit vX.Y.Z"
    )
    assert "dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/amd64/kubectl" in dockerfile, (
        "kubectl download URL must use the pinned KUBECTL_VERSION"
    )
    assert "kubectl.sha512" in dockerfile and "sha512sum -c" in dockerfile, (
        "kubectl binary must be verified against its published sha512"
    )
