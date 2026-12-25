import importlib.util
import re
import subprocess
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def read_project_file(path: str) -> str:
    return (PROJECT_ROOT / path).read_text(encoding="utf-8")


def load_python_runtime_check_module():
    tool_path = PROJECT_ROOT / "tools" / "check_python_runtime.py"
    module_spec = importlib.util.spec_from_file_location(
        "check_python_runtime", tool_path
    )
    assert module_spec is not None
    assert module_spec.loader is not None
    module = importlib.util.module_from_spec(module_spec)
    module_spec.loader.exec_module(module)
    return module


def test_deploy_script_requires_python_311_or_newer():
    deploy = read_project_file("deploy.sh")

    assert "tools/check_python_runtime.py" in deploy
    assert "sys.version_info >=" not in deploy
    assert "需要 >= 3.11" in deploy


def test_python_runtime_check_accepts_only_supported_versions():
    runtime_check = load_python_runtime_check_module()

    assert runtime_check.MIN_PYTHON == (3, 11)
    assert runtime_check.is_supported_python((3, 10)) is False
    assert runtime_check.is_supported_python((3, 11)) is True
    assert runtime_check.is_supported_python((3, 12)) is True


def test_python_runtime_check_cli_accepts_the_current_python():
    result = subprocess.run(
        [sys.executable, str(PROJECT_ROOT / "tools" / "check_python_runtime.py")],
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def test_dockerfile_always_installs_base_and_conditionally_installs_agentscope():
    docker = read_project_file("Dockerfile")
    pip_install_block = re.search(
        r"RUN python -m pip install --no-cache-dir -r requirements-lock\.txt \\\n+(?P<conditional>.*?\n\s*fi)",
        docker,
        re.DOTALL,
    )

    assert docker.startswith("FROM python:3.11")
    assert "ARG INSTALL_AGENTSCOPE=false" in docker
    assert pip_install_block is not None

    run_block = pip_install_block.group(0)
    conditional_block = pip_install_block.group("conditional")
    true_branch = re.search(
        r'if \[ "\$INSTALL_AGENTSCOPE" = "true" \]; then \\\n+(?P<body>.*?)\n\s*fi',
        conditional_block,
        re.DOTALL,
    )

    # The image builds from the pinned lockfile, never the loose requirements.
    assert "pip install --no-cache-dir -r requirements.txt" not in docker
    assert run_block.index("pip install --no-cache-dir -r requirements-lock.txt") < run_block.index(
        'if [ "$INSTALL_AGENTSCOPE" = "true" ]'
    )
    assert true_branch is not None
    assert "requirements-agentscope.txt" in true_branch.group("body")
    assert run_block.count("requirements-agentscope.txt") == 1


def test_optional_agentscope_requirements_use_the_reviewed_exact_pin():
    optional_requirements = read_project_file("requirements-agentscope.txt")

    assert "Requires Python 3.11+" in optional_requirements
    assert "agentscope==2.0.4.post1" in optional_requirements
    assert "agentscope>=" not in optional_requirements


def test_active_deployment_and_milestone_documents_require_python_311():
    for path in (
        "AGENTS.md",
        "CLAUDE.md",
        "CODEBUDDY.md",
        "docs/README.md",
        "docs/references/deployment-guide.md",
        "docs/specs/phase65-release-baseline.md",
    ):
        assert "Python 3.11+" in read_project_file(path), path


def test_agent_instructions_require_confirmation_for_directional_architecture():
    for path in ("AGENTS.md", "CLAUDE.md", "CODEBUDDY.md"):
        instructions = read_project_file(path)

        assert "## 方向性架构决策门禁" in instructions, path
        assert "必须先询问用户" in instructions, path
