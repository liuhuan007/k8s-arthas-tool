"""Verify the optional AgentScope 2.x runtime against a pinned wheel artifact."""

from __future__ import annotations

import argparse
import base64
import csv
from contextlib import suppress
import hashlib
import importlib
import inspect
import io
import json
import os
from pathlib import Path, PurePosixPath
import sys
from typing import Any
import zipfile


EXPECTED_VERSION = "2.0.4.post1"
EXPECTED_WHEEL_SHA256 = "ec4fe650e0e666687bf44343cead524ac8a1b1d871061bb3bf06d148f463ecf8"
RUNTIME_ENV = "AGENTSCOPE_RUNTIME_DIR"
WHEEL_ENV = "AGENTSCOPE_WHEEL_PATH"
DIST_INFO = f"agentscope-{EXPECTED_VERSION}.dist-info"

REQUIRED_SYMBOLS = {
    "agentscope.agent": ("Agent", "ContextConfig", "ModelConfig", "ReActConfig"),
    "agentscope.model": ("ChatModelBase",),
    "agentscope.formatter": ("FormatterBase",),
    "agentscope.state": ("AgentState", "TaskContext"),
    "agentscope.tool": ("Toolkit", "ToolResponse", "ToolBase"),
    "agentscope.skill": ("Skill", "SkillLoaderBase", "LocalSkillLoader"),
    "agentscope.mcp": ("MCPClient", "StdioMCPConfig", "HttpMCPConfig"),
    "agentscope.workspace": ("WorkspaceBase", "LocalWorkspace"),
    "agentscope.event": (
        "AgentEvent",
        "RequireUserConfirmEvent",
        "RequireExternalExecutionEvent",
        "ExternalExecutionResultEvent",
    ),
}

REQUIRED_PARAMETERS = {
    "agentscope.agent.Agent": {
        "name",
        "system_prompt",
        "model",
        "toolkit",
        "middlewares",
        "state",
        "offloader",
        "model_config",
        "context_config",
        "react_config",
    },
    "agentscope.tool.Toolkit": {
        "tools",
        "skills_or_loaders",
        "mcps",
        "tool_groups",
        "skill_instruction_template",
    },
    "agentscope.skill.LocalSkillLoader": {"directory", "scan_subdir"},
    "agentscope.tool.Toolkit.get_skill_instructions": {"activated_groups"},
    "agentscope.tool.Toolkit.call_tool": {"tool_call", "state"},
    "agentscope.workspace.LocalWorkspace": {
        "workdir",
        "workspace_id",
        "default_mcps",
        "skill_paths",
        "instructions",
    },
}


def _report(status: str, reason: str, **details: Any) -> dict[str, Any]:
    return {"status": status, "version": EXPECTED_VERSION, "reason": reason, **details}


def _incompatible(reason: str, **details: Any) -> dict[str, Any]:
    return _report("incompatible", reason, **details)


def _contained_path(root: Path, relative_path: str) -> Path:
    pure_path = PurePosixPath(relative_path)
    if pure_path.is_absolute() or ".." in pure_path.parts:
        raise ValueError(f"unsafe installation path: {relative_path}")
    candidate = (root / Path(*pure_path.parts)).resolve()
    if not candidate.is_relative_to(root):
        raise ValueError(f"installation path escapes runtime: {relative_path}")
    return candidate


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _resolve_artifacts(
    runtime_dir: Path | None, wheel_path: Path | None
) -> tuple[Path, Path] | dict[str, Any]:
    runtime_value = runtime_dir or _path_from_environment(RUNTIME_ENV)
    wheel_value = wheel_path or _path_from_environment(WHEEL_ENV)
    if runtime_value is None and wheel_value is None:
        return _report(
            "not-installed",
            "Verified AgentScope runtime and wheel were not provided",
        )
    if runtime_value is None or wheel_value is None:
        return _incompatible("Both verified AgentScope runtime and wheel are required")

    runtime = runtime_value.resolve()
    wheel = wheel_value.resolve()
    if not runtime.is_dir() or not wheel.is_file():
        return _incompatible("Verified AgentScope runtime or wheel artifact is missing")
    return runtime, wheel


def _path_from_environment(name: str) -> Path | None:
    value = os.environ.get(name)
    return Path(value) if value else None


def _wheel_files(wheel_path: Path) -> dict[str, bytes]:
    with zipfile.ZipFile(wheel_path) as wheel:
        names = wheel.namelist()
        if len(names) != len(set(names)):
            raise ValueError("wheel contains duplicate file entries")
        files = {
            name: wheel.read(name)
            for name in names
            if not name.endswith("/")
            and (name.startswith("agentscope/") or name.startswith(f"{DIST_INFO}/"))
        }
    if f"{DIST_INFO}/METADATA" not in files or f"{DIST_INFO}/RECORD" not in files:
        raise ValueError("wheel lacks the expected AgentScope distribution metadata")
    return files


def _validate_wheel_runtime_match(
    runtime_dir: Path, wheel_path: Path
) -> dict[str, bytes] | dict[str, Any]:
    if _sha256_file(wheel_path) != EXPECTED_WHEEL_SHA256:
        return _incompatible("Wheel SHA-256 does not match the exact pinned artifact")
    try:
        wheel_files = _wheel_files(wheel_path)
    except (OSError, ValueError, zipfile.BadZipFile) as error:
        return _incompatible(f"Wheel artifact cannot be verified: {error}")

    for relative_path, expected_content in wheel_files.items():
        if relative_path.endswith("/RECORD"):
            continue
        try:
            installed_file = _contained_path(runtime_dir, relative_path)
        except ValueError as error:
            return _incompatible(f"Wheel path validation failed: {error}")
        if not installed_file.is_file() or installed_file.read_bytes() != expected_content:
            return _incompatible(
                f"Wheel contents do not match runtime installation: {relative_path}"
            )

    record_result = _validate_runtime_record(runtime_dir, wheel_files)
    if record_result is not None:
        return record_result
    return wheel_files


def _validate_runtime_record(
    runtime_dir: Path, wheel_files: dict[str, bytes]
) -> dict[str, Any] | None:
    record_relative_path = f"{DIST_INFO}/RECORD"
    try:
        record_path = _contained_path(runtime_dir, record_relative_path)
        rows = list(csv.reader(io.StringIO(record_path.read_text(encoding="utf-8"))))
    except (OSError, UnicodeDecodeError, ValueError) as error:
        return _incompatible(f"Runtime RECORD cannot be verified: {error}")

    record_hashes = {}
    for row in rows:
        if len(row) != 3:
            return _incompatible("Runtime RECORD has an invalid row")
        relative_path, hash_value, _size = row
        if not (
            relative_path.startswith("agentscope/")
            or relative_path.startswith(f"{DIST_INFO}/")
        ):
            continue
        try:
            installed_file = _contained_path(runtime_dir, relative_path)
        except ValueError as error:
            return _incompatible(f"Runtime RECORD path validation failed: {error}")
        if not installed_file.is_file():
            return _incompatible(f"Runtime RECORD file is missing: {relative_path}")
        if hash_value:
            algorithm, separator, encoded_digest = hash_value.partition("=")
            if algorithm != "sha256" or not separator:
                return _incompatible(f"Runtime RECORD hash is invalid: {relative_path}")
            actual_digest = base64.urlsafe_b64encode(
                hashlib.sha256(installed_file.read_bytes()).digest()
            ).decode().rstrip("=")
            if actual_digest != encoded_digest:
                return _incompatible(f"Runtime RECORD hash does not match: {relative_path}")
            record_hashes[relative_path] = hash_value
        elif relative_path != record_relative_path and "__pycache__/" not in relative_path:
            return _incompatible(f"Runtime RECORD omits a source hash: {relative_path}")

    required_paths = set(wheel_files) - {record_relative_path}
    missing_record_paths = sorted(required_paths - set(record_hashes))
    if missing_record_paths:
        return _incompatible(
            f"Runtime RECORD omits wheel installation files: {missing_record_paths[0]}"
        )
    return None


def _prepare_verified_runtime_imports(runtime_dir: Path) -> Any | None:
    # Keep verified classes stable across repeated checks. Reloading only the
    # agentscope package breaks isinstance checks in already imported adapters.
    loaded = sys.modules.get("agentscope")
    if loaded is not None and not _module_is_from_runtime(loaded, runtime_dir):
        raise ValueError("AgentScope already loaded from outside the verified runtime")
    import_paths = [runtime_dir]
    if sys.platform == "win32":
        for relative_path in ("win32", "win32/lib", "pythonwin", "pywin32_system32"):
            candidate = (runtime_dir / relative_path).resolve()
            if not candidate.is_dir() or not candidate.is_relative_to(runtime_dir):
                raise ValueError(f"verified runtime lacks required pywin32 directory: {relative_path}")
            if relative_path != "pywin32_system32":
                import_paths.append(candidate)
        dll_directory = (runtime_dir / "pywin32_system32").resolve()
        dll_handle = os.add_dll_directory(str(dll_directory))
    else:
        dll_handle = None

    for path in reversed(import_paths):
        path_string = str(path)
        with suppress(ValueError):
            sys.path.remove(path_string)
        sys.path.insert(0, path_string)
    return dll_handle


def _module_is_from_runtime(module: Any, runtime_dir: Path) -> bool:
    module_file = getattr(module, "__file__", None)
    return bool(module_file) and Path(module_file).resolve().is_relative_to(runtime_dir)


def _missing_parameters(callable_object: Any, expected: set[str]) -> list[str]:
    actual = set(inspect.signature(callable_object).parameters)
    return sorted(expected - actual)


def verify_contract(
    *,
    runtime_dir: Path | None = None,
    wheel_path: Path | None = None,
    python_version: tuple[int, int] | None = None,
) -> dict[str, Any]:
    """Return a JSON-serializable, fail-closed compatibility report."""
    active_python_version = python_version or sys.version_info[:2]
    if active_python_version < (3, 11):
        return _incompatible("Python 3.11+ is required")

    artifacts = _resolve_artifacts(runtime_dir, wheel_path)
    if isinstance(artifacts, dict):
        return artifacts
    runtime, wheel = artifacts

    wheel_files = _validate_wheel_runtime_match(runtime, wheel)
    if isinstance(wheel_files, dict) and "status" in wheel_files:
        return wheel_files

    dll_handle = None
    try:
        dll_handle = _prepare_verified_runtime_imports(runtime)
        if sys.platform == "win32":
            pywintypes = importlib.import_module("pywintypes")
            win32api = importlib.import_module("win32api")
        agentscope = importlib.import_module("agentscope")
        modules = {
            module_name: importlib.import_module(module_name)
            for module_name in REQUIRED_SYMBOLS
        }
        if not _module_is_from_runtime(agentscope, runtime) or any(
            not _module_is_from_runtime(module, runtime) for module in modules.values()
        ):
            return _incompatible("Imported AgentScope module is outside the verified runtime")
    except (ImportError, ModuleNotFoundError, OSError, ValueError) as error:
        return _incompatible(f"Verified AgentScope runtime cannot be imported: {error}")
    finally:
        if dll_handle is not None:
            dll_handle.close()

    if getattr(agentscope, "__version__", None) != EXPECTED_VERSION:
        return _incompatible("Imported AgentScope version does not match the exact pin")

    missing_symbols = {
        module_name: [
            symbol for symbol in symbols if not hasattr(modules[module_name], symbol)
        ]
        for module_name, symbols in REQUIRED_SYMBOLS.items()
    }
    missing_symbols = {
        module_name: symbols
        for module_name, symbols in missing_symbols.items()
        if symbols
    }
    if missing_symbols:
        return _incompatible(
            "Required AgentScope public symbols are missing",
            missing_symbols=missing_symbols,
        )

    toolkit = modules["agentscope.tool"].Toolkit
    callables = {
        "agentscope.agent.Agent": modules["agentscope.agent"].Agent,
        "agentscope.tool.Toolkit": toolkit,
        "agentscope.skill.LocalSkillLoader": modules["agentscope.skill"].LocalSkillLoader,
        "agentscope.tool.Toolkit.get_skill_instructions": toolkit.get_skill_instructions,
        "agentscope.tool.Toolkit.call_tool": toolkit.call_tool,
        "agentscope.workspace.LocalWorkspace": modules["agentscope.workspace"].LocalWorkspace,
    }
    missing_parameters = {
        name: _missing_parameters(callable_object, REQUIRED_PARAMETERS[name])
        for name, callable_object in callables.items()
    }
    missing_parameters = {
        name: parameters
        for name, parameters in missing_parameters.items()
        if parameters
    }
    if missing_parameters:
        return _incompatible(
            "Required AgentScope public parameters are missing",
            missing_parameters=missing_parameters,
        )

    if not hasattr(toolkit(), "builtin_skill_viewer"):
        return _incompatible("Toolkit lacks builtin_skill_viewer")

    details: dict[str, Any] = {
        "wheel_sha256": EXPECTED_WHEEL_SHA256,
        "runtime_verified": True,
        "wheel_verified": True,
    }
    if sys.platform == "win32":
        if not _module_is_from_runtime(pywintypes, runtime) or not _module_is_from_runtime(
            win32api, runtime
        ):
            return _incompatible("Imported pywin32 extension is outside the verified runtime")
        dll = Path(pywintypes.__file__).resolve()
        extension = Path(win32api.__file__).resolve()
        if dll.suffix.lower() != ".dll" or extension.suffix.lower() != ".pyd":
            return _incompatible("Expected native pywin32 extensions")
        details["pywin32"] = {
            "verified": True,
            "pywintypes_file": str(dll),
            "win32api_file": str(extension),
        }
    return _report("compatible", "AgentScope 2.x runtime contract verified", **details)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--runtime-dir", type=Path)
    parser.add_argument("--wheel-path", type=Path)
    arguments = parser.parse_args(argv)
    try:
        report = verify_contract(
            runtime_dir=arguments.runtime_dir,
            wheel_path=arguments.wheel_path,
        )
    except Exception as error:
        report = _incompatible(f"Verifier failed closed: {type(error).__name__}")
    sys.stdout.write(json.dumps(report, ensure_ascii=False, sort_keys=True) + "\n")
    return 0 if report["status"] == "compatible" else 1


if __name__ == "__main__":
    raise SystemExit(main())
