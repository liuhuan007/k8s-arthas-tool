import ast
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]

CAPABILITY_PRODUCTION_PATHS = (
    ROOT / "api" / "task_center.py",
    ROOT / "backend" / "core" / "diagnosis_capabilities.py",
    ROOT / "services" / "authorization_service.py",
)

CONNECTION_PRODUCTION_PATHS = (
    ROOT / "server.py",
    ROOT / "api" / "task_center.py",
    ROOT / "api" / "pool_apis.py",
    ROOT / "api" / "pod_apis.py",
    ROOT / "api" / "connection_detail.py",
    ROOT / "api" / "mcp_proxy.py",
    ROOT / "backend" / "app_context.py",
    ROOT / "backend" / "core" / "connection_pool.py",
)


def _source(path):
    return path.read_text(encoding="utf-8")


def _legacy_connection_sql_violations(path):
    violations = []
    tree = ast.parse(_source(path))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            normalized = node.value.lower()
            if "connections" in normalized and re.search(r"(?<!owner_)\buser_id\b", normalized):
                violations.append((node.lineno, "sql", node.value.strip()))
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in {"insert", "update"} or len(node.args) < 2:
            continue
        table_arg, values_arg = node.args[:2]
        if not isinstance(table_arg, ast.Constant) or table_arg.value != "connections":
            continue
        if not isinstance(values_arg, ast.Dict):
            continue
        keys = {
            key.value
            for key in values_arg.keys
            if isinstance(key, ast.Constant) and isinstance(key.value, str)
        }
        if "user_id" in keys:
            violations.append((node.lineno, "write", "user_id"))
    return violations


def test_capability_production_paths_do_not_reference_deleted_bridge_tables():
    violations = []
    for path in CAPABILITY_PRODUCTION_PATHS:
        source = _source(path)
        for table in ("capability_user_groups", "user_group_members"):
            if table in source:
                violations.append(f"{path.relative_to(ROOT)}:{table}")

    assert violations == []


def test_connection_sql_and_writes_use_owner_user_id_only():
    violations = []
    for path in CONNECTION_PRODUCTION_PATHS:
        for line, kind, detail in _legacy_connection_sql_violations(path):
            violations.append(f"{path.relative_to(ROOT)}:{line}:{kind}:{detail}")

    assert violations == []


def test_runtime_connection_metadata_uses_owner_user_id():
    source_by_path = {path.relative_to(ROOT).as_posix(): _source(path) for path in CONNECTION_PRODUCTION_PATHS}
    forbidden_patterns = {
        "backend/app_context.py": (
            r'"user_id"\s*:\s*user_id',
            r"entry\.get\('user_id'\)",
            r"(?<!owner_)\buser_id=user_id\b",
        ),
        "backend/core/connection_pool.py": (
            r"(?<!owner_)\buser_id:\s*Optional\[int\]",
            r'"user_id"\s*:\s*self\.user_id',
            r"pool_conn\.user_id\b",
        ),
        "api/pool_apis.py": (
            r"pool_conn\.user_id\b",
            r"c\.get\('user_id'\)",
            r"(?<!owner_)\buser_id=current_user\.id\b",
        ),
        "api/pod_apis.py": (
            r"entry\.get\('user_id'\)",
            r"(?<!owner_)\buser_id=current_user\.id\b",
        ),
        "api/mcp_proxy.py": (
            r"entry\.get\('user_id'\)\s*==\s*current_user\.id",
            r"entry\.get\('user_id'\)\s*!=\s*current_user\.id",
            r'"user_id"\s*:\s*row\[\'owner_user_id\'\]',
        ),
        "server.py": (
            r"entry\.get\('user_id'\)\s*!=\s*current_user\.id",
            r"row\.get\('user_id'\)\s*!=\s*current_user\.id",
            r"(?<!owner_)\buser_id=current_user\.id\b",
        ),
    }
    violations = []
    for relative_path, patterns in forbidden_patterns.items():
        source = source_by_path[relative_path]
        violations.extend(
            f"{relative_path}:{pattern}"
            for pattern in patterns
            if re.search(pattern, source)
        )

    assert violations == []
