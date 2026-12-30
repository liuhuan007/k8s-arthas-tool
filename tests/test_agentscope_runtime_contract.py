import asyncio
import importlib
import inspect
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
import zipfile

import pytest


_AGENTSCOPE_RUNTIME_DIR = os.environ.get("AGENTSCOPE_RUNTIME_DIR")
_AGENTSCOPE_WHEEL_PATH = os.environ.get("AGENTSCOPE_WHEEL_PATH")
_AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED = bool(
    _AGENTSCOPE_RUNTIME_DIR and _AGENTSCOPE_WHEEL_PATH
)
# AgentScope is an OPTIONAL, DEFERRED runtime (see docs/plans/11-intelligent-diagnosis-platform-roadmap.md,
# "Deferred" section). These tests exercise the REAL verified AgentScope wheel/runtime and require it to be
# provided via AGENTSCOPE_RUNTIME_DIR / AGENTSCOPE_WHEEL_PATH. When absent, skipping them is EXPECTED and by
# design: a deferred feature gap, NOT a legacy bug.
_AGENTSCOPE_DEFERRED_REASON = (
    "AgentScope runtime is optional/deferred; the verified wheel/runtime was not provided "
    "(set AGENTSCOPE_RUNTIME_DIR and AGENTSCOPE_WHEEL_PATH). Skipped by design - not a legacy bug."
)


PROJECT_ROOT = Path(__file__).resolve().parents[1]
VERIFIER = PROJECT_ROOT / "tools" / "verify_agentscope_contract.py"
TOOLS_DIRECTORY = PROJECT_ROOT / "tools"
RUNTIME_ENV = "AGENTSCOPE_RUNTIME_DIR"
WHEEL_ENV = "AGENTSCOPE_WHEEL_PATH"

if str(TOOLS_DIRECTORY) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIRECTORY))


def run_verifier(
    *,
    runtime_dir: Path | None = None,
    wheel_path: Path | None = None,
    pythonpath: tuple[Path, ...] = (),
) -> tuple[subprocess.CompletedProcess[str], dict]:
    environment = os.environ.copy()
    environment.pop(RUNTIME_ENV, None)
    environment.pop(WHEEL_ENV, None)
    environment["PYTHONPATH"] = os.pathsep.join(map(str, pythonpath))
    environment["PYTHONNOUSERSITE"] = "1"
    if runtime_dir is not None:
        environment[RUNTIME_ENV] = str(runtime_dir)
    if wheel_path is not None:
        environment[WHEEL_ENV] = str(wheel_path)

    command = [str(sys.executable), "-S", str(VERIFIER)]
    result = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    output_lines = [line for line in result.stdout.splitlines() if line]
    assert len(output_lines) == 1
    return result, json.loads(output_lines[0])


def run_main_with_version_info(major: int, minor: int):
    environment = os.environ.copy()
    environment.pop(RUNTIME_ENV, None)
    environment.pop(WHEEL_ENV, None)
    environment["PYTHONPATH"] = ""
    environment["PYTHONNOUSERSITE"] = "1"
    script = (
        "import importlib.util, sys; "
        f"spec=importlib.util.spec_from_file_location('contract_verifier', {str(VERIFIER)!r}); "
        "module=importlib.util.module_from_spec(spec); spec.loader.exec_module(module); "
        f"module.sys.version_info=({major}, {minor}); "
        "raise SystemExit(module.main([]))"
    )
    result = subprocess.run(
        [str(sys.executable), "-S", "-c", script],
        cwd=PROJECT_ROOT,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    output_lines = [line for line in result.stdout.splitlines() if line]
    assert len(output_lines) == 1
    return result, json.loads(output_lines[0])


@pytest.fixture
def verified_artifacts() -> tuple[Path, Path]:
    runtime_value = os.environ.get(RUNTIME_ENV)
    wheel_value = os.environ.get(WHEEL_ENV)
    if not runtime_value or not wheel_value:
        pytest.skip("verified AgentScope runtime and wheel were not provided")

    runtime_dir = Path(runtime_value)
    wheel_path = Path(wheel_value)
    if not runtime_dir.is_dir() or not wheel_path.is_file():
        pytest.skip("verified AgentScope runtime and wheel are unavailable")
    return runtime_dir, wheel_path


def activate_verified_runtime(artifacts: tuple[Path, Path]) -> Path:
    runtime_dir, wheel_path = artifacts
    verifier = importlib.import_module("verify_agentscope_contract")
    report = verifier.verify_contract(runtime_dir=runtime_dir, wheel_path=wheel_path)
    assert report["status"] == "compatible", report
    return runtime_dir.resolve()


def assert_runtime_module(module_name: str, runtime_dir: Path):
    module = importlib.import_module(module_name)
    module_file = Path(module.__file__).resolve()
    assert module_file.is_relative_to(runtime_dir)
    return module


def extract_wheel_runtime(tmp_path: Path, wheel_path: Path) -> Path:
    isolated_runtime_dir = tmp_path / "isolated-runtime"
    isolated_runtime_root = isolated_runtime_dir.resolve()
    with zipfile.ZipFile(wheel_path) as wheel:
        for member in wheel.infolist():
            if member.is_dir() or not member.filename.startswith(
                ("agentscope/", "agentscope-2.0.4.post1.dist-info/")
            ):
                continue
            member_path = PurePosixPath(member.filename)
            if member_path.is_absolute() or ".." in member_path.parts:
                raise ValueError(f"unsafe wheel member: {member.filename}")
            destination = (isolated_runtime_root / Path(*member_path.parts)).resolve()
            if not destination.is_relative_to(isolated_runtime_root):
                raise ValueError(f"unsafe wheel member: {member.filename}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(wheel.read(member))
    return isolated_runtime_dir


def test_extract_wheel_runtime_rejects_zip_slip_member(tmp_path):
    malicious_wheel = tmp_path / "malicious.whl"
    outside_file = tmp_path / "outside.txt"
    with zipfile.ZipFile(malicious_wheel, "w") as wheel:
        wheel.writestr("agentscope/../../outside.txt", "escaped")

    with pytest.raises(ValueError, match="unsafe wheel member"):
        extract_wheel_runtime(tmp_path, malicious_wheel)

    assert not outside_file.exists()


def test_exact_pin_is_isolated_from_base_requirements():
    optional_requirements = (PROJECT_ROOT / "requirements-agentscope.txt").read_text(
        encoding="utf-8"
    )
    base_requirements = (PROJECT_ROOT / "requirements.txt").read_text(encoding="utf-8")

    assert "agentscope==2.0.4.post1" in optional_requirements
    assert "agentscope" not in base_requirements.lower()


def test_missing_optional_artifacts_returns_one_not_installed_json():
    result, report = run_verifier()

    assert result.returncode == 1
    assert report["status"] == "not-installed"
    assert report["version"] == "2.0.4.post1"


def test_cli_main_uses_actual_low_interpreter_version_for_incompatible_json():
    result, report = run_main_with_version_info(3, 10)

    assert result.returncode == 1
    assert report == {
        "reason": "Python 3.11+ is required",
        "status": "incompatible",
        "version": "2.0.4.post1",
    }


def test_cli_parser_rejects_python_version_override():
    result = subprocess.run(
        [str(sys.executable), "-S", str(VERIFIER), "--python-version", "3.11"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert result.stdout == ""
    assert "unrecognized arguments: --python-version 3.11" in result.stderr


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_reverification_keeps_message_class_identity(verified_artifacts, verified_agentscope_runtime):
    from agentscope.message import TextBlock
    activate_verified_runtime(verified_artifacts)
    assert importlib.import_module("agentscope.message").TextBlock is TextBlock


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_verified_wheel_runtime_and_real_pywin32_extensions_are_reported(
    verified_artifacts,
):
    runtime_dir, wheel_path = verified_artifacts
    result, report = run_verifier(runtime_dir=runtime_dir, wheel_path=wheel_path)

    assert result.returncode == 0
    assert report["status"] == "compatible"
    if sys.platform == "win32":
        assert Path(report["pywin32"]["pywintypes_file"]).suffix == ".dll"
        assert Path(report["pywin32"]["win32api_file"]).suffix == ".pyd"
        assert Path(report["pywin32"]["pywintypes_file"]).resolve().is_relative_to(
            runtime_dir.resolve()
        )
        assert Path(report["pywin32"]["win32api_file"]).resolve().is_relative_to(
            runtime_dir.resolve()
        )
    else:
        assert "pywin32" not in report


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_same_version_source_tree_is_rejected_before_import(
    tmp_path, verified_artifacts
):
    runtime_dir, wheel_path = verified_artifacts
    shim_runtime = tmp_path / "same-version-shim"
    shutil.copytree(runtime_dir / "agentscope", shim_runtime / "agentscope")
    shutil.copytree(
        runtime_dir / "agentscope-2.0.4.post1.dist-info",
        shim_runtime / "agentscope-2.0.4.post1.dist-info",
    )
    shim_init = shim_runtime / "agentscope" / "__init__.py"
    shim_init.write_bytes(shim_init.read_bytes() + b"\n# same-version source shim\n")

    result, report = run_verifier(runtime_dir=shim_runtime, wheel_path=wheel_path)

    assert result.returncode == 1
    assert report["status"] == "incompatible"
    assert "wheel" in report["reason"].lower()


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_tampered_wheel_is_rejected(verified_artifacts, tmp_path):
    runtime_dir, wheel_path = verified_artifacts
    tampered_wheel = tmp_path / wheel_path.name
    shutil.copyfile(wheel_path, tampered_wheel)
    with tampered_wheel.open("ab") as output:
        output.write(b"tampered")

    result, report = run_verifier(runtime_dir=runtime_dir, wheel_path=tampered_wheel)

    assert result.returncode == 1
    assert report["status"] == "incompatible"
    assert "sha-256" in report["reason"].lower()


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_tampered_runtime_installation_file_is_rejected(verified_artifacts, tmp_path):
    runtime_dir, wheel_path = verified_artifacts
    shared_file = runtime_dir / "agentscope" / "__init__.py"
    shared_content = shared_file.read_bytes()
    isolated_runtime = extract_wheel_runtime(tmp_path, wheel_path)
    installed_file = isolated_runtime / "agentscope" / "__init__.py"
    installed_file.write_bytes(installed_file.read_bytes() + b"\n# contract test mutation\n")
    result, report = run_verifier(runtime_dir=isolated_runtime, wheel_path=wheel_path)

    assert result.returncode == 1
    assert report["status"] == "incompatible"
    assert "wheel" in report["reason"].lower()
    assert shared_file.read_bytes() == shared_content


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_untrusted_pth_payload_is_never_executed(verified_artifacts, tmp_path):
    runtime_dir, wheel_path = verified_artifacts
    sentinel = tmp_path / "pth-executed.txt"
    malicious_directory = tmp_path / "malicious-pythonpath"
    malicious_directory.mkdir()
    malicious_pth = malicious_directory / "agentscope-contract-sentinel.pth"
    malicious_pth.write_text(
        "import pathlib; pathlib.Path(" + repr(str(sentinel)) + ").write_text('ran')\n",
        encoding="utf-8",
    )
    result, report = run_verifier(
        runtime_dir=runtime_dir,
        wheel_path=wheel_path,
        pythonpath=(malicious_directory,),
    )

    assert result.returncode == 0
    assert report["status"] == "compatible"
    assert not sentinel.exists()


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_direct_public_api_symbols_and_provenance_match_contract(verified_artifacts):
    runtime_dir = activate_verified_runtime(verified_artifacts)
    expected_symbols = {
        "agentscope.agent": {"Agent", "ContextConfig", "ModelConfig", "ReActConfig"},
        "agentscope.model": {"ChatModelBase"},
        "agentscope.formatter": {"FormatterBase"},
        "agentscope.state": {"AgentState", "TaskContext"},
        "agentscope.tool": {"Toolkit", "ToolResponse", "ToolBase"},
        "agentscope.skill": {"Skill", "SkillLoaderBase", "LocalSkillLoader"},
        "agentscope.mcp": {"MCPClient", "StdioMCPConfig", "HttpMCPConfig"},
        "agentscope.workspace": {"WorkspaceBase", "LocalWorkspace"},
        "agentscope.event": {
            "AgentEvent",
            "RequireUserConfirmEvent",
            "RequireExternalExecutionEvent",
            "ExternalExecutionResultEvent",
        },
    }
    modules = {
        module_name: assert_runtime_module(module_name, runtime_dir)
        for module_name in expected_symbols
    }
    for module_name, symbols in expected_symbols.items():
        assert symbols <= set(vars(modules[module_name]))

    assert {"name", "system_prompt", "model", "toolkit", "middlewares", "state", "offloader", "model_config", "context_config", "react_config"} <= set(
        inspect.signature(modules["agentscope.agent"].Agent).parameters
    )
    assert {"tools", "skills_or_loaders", "mcps", "tool_groups", "skill_instruction_template"} <= set(
        inspect.signature(modules["agentscope.tool"].Toolkit).parameters
    )
    assert {"directory", "scan_subdir"} <= set(
        inspect.signature(modules["agentscope.skill"].LocalSkillLoader).parameters
    )
    assert {"tool_call", "state"} <= set(
        inspect.signature(modules["agentscope.tool"].Toolkit.call_tool).parameters
    )
    assert "activated_groups" in inspect.signature(
        modules["agentscope.tool"].Toolkit.get_skill_instructions
    ).parameters
    assert {"workdir", "workspace_id", "default_mcps", "skill_paths", "instructions"} <= set(
        inspect.signature(modules["agentscope.workspace"].LocalWorkspace).parameters
    )
    assert hasattr(modules["agentscope.tool"].Toolkit(), "builtin_skill_viewer")


@pytest.mark.skipif(not _AGENTSCOPE_VERIFIED_RUNTIME_PROVIDED, reason=_AGENTSCOPE_DEFERRED_REASON)
def test_skill_viewer_returns_only_markdown_without_executing_skill_scripts(
    tmp_path, verified_artifacts
):
    activate_verified_runtime(verified_artifacts)

    from agentscope.skill import LocalSkillLoader
    from agentscope.state import AgentState
    from agentscope.tool import Toolkit

    skill_root = tmp_path / "sample-skill"
    skill_root.mkdir()
    marker = tmp_path / "script-ran.txt"
    (skill_root / "SKILL.md").write_text(
        "---\nname: sample-skill\ndescription: Safe test skill\n---\n# Markdown body\n",
        encoding="utf-8",
    )
    scripts = skill_root / "scripts"
    scripts.mkdir()
    (scripts / "must-not-run.py").write_text(
        f"from pathlib import Path; Path({str(marker)!r}).write_text('ran')\n",
        encoding="utf-8",
    )

    loader = LocalSkillLoader(str(tmp_path), scan_subdir=True)
    skill = asyncio.run(loader.list_skills())[0]
    toolkit = Toolkit(skills_or_loaders=[loader])
    chunk = asyncio.run(
        toolkit.builtin_skill_viewer.tool.call("sample-skill", AgentState())
    )

    assert skill.markdown == "# Markdown body"
    assert chunk.content[0].text == "# Markdown body"
    assert not marker.exists()
