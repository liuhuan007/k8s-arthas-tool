from __future__ import annotations

from pathlib import Path

from backend.agent.diagnosis_role_contracts import (
    AgentDelegationTask,
    DiagnosisRoleDefinition,
    DiagnosisRoleResult,
)
from backend.agent.diagnosis_role_registry import DiagnosisRoleRegistry
from backend.agent.diagnosis_role_router import DiagnosisRoleRouter
from services.agent_harness.agent_coordinator import AgentCoordinator


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_ACTIVE_TOKENS = (
    "ExpertDefinition",
    "ExpertTask",
    "ExpertResult",
    "ExpertRegistry",
    "ExpertRouter",
    "ExpertCoordinator",
    "expert_key",
    "agent_expert_tasks",
    "AGENT_EXPERT_RUNTIME",
    "participating_experts",
)
ALLOWED_TEXT_SUFFIXES = {
    ".py",
    ".yaml",
    ".yml",
    ".md",
    ".json",
    ".toml",
    ".ini",
    ".cfg",
    ".txt",
    ".html",
    ".css",
    ".js",
}
EXCLUDED_DIRECTORIES = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    "__pycache__",
    "archive",
    "node_modules",
}
EXCLUDED_FILES = {
    Path(__file__).resolve(),
    ROOT
    / "docs/superpowers/plans/2026-07-24-diagnosis-role-terminology-refactor-implementation-plan.md",
    ROOT
    / "docs/superpowers/specs/2026-07-23-cpu-high-real-diagnosis-closed-loop-and-schema-cleanup-design.md",
    ROOT
    / "docs/superpowers/plans/2026-07-24-database-authority-reset-and-cleanup-implementation-plan.md",
}
SCAN_ROOTS = (
    ROOT / "backend",
    ROOT / "services",
    ROOT / "api",
    ROOT / "data" / "config",
    ROOT / "models",
    ROOT / "docs/plans/11-intelligent-diagnosis-platform-roadmap.md",
    ROOT / "docs/superpowers/plans/2026-07-24-cpu-high-real-diagnosis-closed-loop-implementation-plan.md",
)


def iter_active_files():
    for scan_root in SCAN_ROOTS:
        paths = scan_root.rglob("*") if scan_root.is_dir() else (scan_root,)
        for path in paths:
            if (
                not path.is_file()
                or path.suffix.lower() not in ALLOWED_TEXT_SUFFIXES
                or path.resolve() in EXCLUDED_FILES
                or any(part in EXCLUDED_DIRECTORIES for part in path.parts)
            ):
                continue
            yield path


def test_diagnosis_role_contract_names_are_authoritative():
    assert DiagnosisRoleDefinition.__name__ == "DiagnosisRoleDefinition"
    assert AgentDelegationTask.__name__ == "AgentDelegationTask"
    assert DiagnosisRoleResult.__name__ == "DiagnosisRoleResult"
    assert DiagnosisRoleRegistry.__name__ == "DiagnosisRoleRegistry"
    assert DiagnosisRoleRouter.__name__ == "DiagnosisRoleRouter"
    assert AgentCoordinator.__name__ == "AgentCoordinator"


def test_active_implementation_paths_have_no_legacy_expert_terminology():
    matches = []
    for path in iter_active_files():
        content = path.read_text(encoding="utf-8", errors="ignore")
        for token in FORBIDDEN_ACTIVE_TOKENS:
            if token in content:
                matches.append(f"{path.relative_to(ROOT).as_posix()}: {token}")

    assert matches == []
