from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from .contracts import DiagnosisScope, normalize_security_key, sanitize_problem_text


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_MEMORY_ROOT = PROJECT_ROOT / "data" / "memory"
_MAX_FILE_BYTES = 64 * 1024
_UNSAFE_KEYS = {
    "command",
    "commands",
    "connection",
    "connection_id",
    "token",
    "secret",
    "password",
    "credential",
    "authorization",
    "cookie",
    "shell",
    "script",
    "sql",
    "stdout",
    "stderr",
    "executor",
    "client",
}


class KnowledgeContextLoader:
    def __init__(self, memory_root: str | Path | None = None, database: Any = None, max_cases: int = 20) -> None:
        self._memory_root = Path(memory_root or DEFAULT_MEMORY_ROOT)
        self._database = database
        self._max_cases = max(1, min(int(max_cases), 100))

    def load(
        self,
        scope: DiagnosisScope,
        user_id: int,
        problem_analysis: Any = None,
    ) -> dict[str, Any]:
        if not isinstance(scope, DiagnosisScope):
            raise ValueError("scope must be a DiagnosisScope")
        result = {
            "profile": "",
            "semantic_memory": "",
            "playbooks": "",
            "skill_refs": [],
            "skill_cards": [],
            "episodic_cases": [],
            "sources": [],
        }
        if scope.scope_type == "service":
            directory = self._service_directory(scope)
            profile = self._read_profile(directory)
            memory = self._read_first(directory, ("MEMORY.md",))
            playbooks = self._read_first(directory, ("PLAYBOOKS.md",))
            result["profile"] = profile[0]
            result["semantic_memory"] = memory[0]
            result["playbooks"] = playbooks[0]
            result["sources"] = [source for source in (profile[1], memory[1], playbooks[1]) if source]
            result["skill_refs"] = profile[2]
            result["skill_cards"] = self._load_skill_cards(profile[2], int(user_id))
        symptom = problem_analysis.get("symptom") if isinstance(problem_analysis, dict) else {}
        symptom_type = str(symptom.get("type") or "").strip() if isinstance(symptom, dict) else ""
        result["episodic_cases"] = self._load_cases(scope, int(user_id), symptom_type)
        return result

    def load_skill_bindings(self, scope: DiagnosisScope, user_id: int) -> dict[str, Any]:
        if not isinstance(scope, DiagnosisScope) or scope.scope_type != "service":
            return {"skill_refs": [], "skill_cards": []}
        profile = self._read_profile(self._service_directory(scope))
        return {
            "skill_refs": profile[2],
            "skill_cards": self._load_skill_cards(profile[2], int(user_id)),
        }

    def _service_directory(self, scope: DiagnosisScope) -> Path:
        root = Path(os.path.abspath(os.fspath(self._memory_root)))
        parts = [self._safe_segment(scope.cluster_name), self._safe_segment(scope.namespace), self._safe_segment(scope.service_name)]
        directory = root / "services" / parts[0] / parts[1] / parts[2]
        try:
            if os.path.commonpath([str(root), str(directory)]) != str(root):
                raise ValueError("memory path escaped root")
        except ValueError as exc:
            raise ValueError("memory path escaped root") from exc
        return directory

    @staticmethod
    def _safe_segment(value: str) -> str:
        text = str(value or "").strip()
        # \w 含 Unicode 字母数字：集群/服务按 kubeconfig 实名注册，中文名是常态；
        # 分隔符、相对段、空段与超长段仍被拒绝，路径穿越防护不变。
        if not text or not re.fullmatch(r"[\w.-]{1,128}", text) or text in {".", ".."}:
            raise ValueError("unsafe memory scope segment")
        return text

    def _read_first(self, directory: Path, names: tuple[str, ...]) -> tuple[str, str]:
        for name in names:
            path = directory / name
            if not self._is_confined(path):
                continue
            if not path.exists():
                continue
            if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_FILE_BYTES:
                continue
            content = self._sanitize_text(path.read_text(encoding="utf-8", errors="replace"))
            if content:
                return content, self._public_source(path)
        return "", ""

    def _read_profile(self, directory: Path) -> tuple[str, str, list[str]]:
        profile_content = ""
        profile_source = ""
        skill_refs = []
        for name in ("PROFILE.md", "PROFILE.yaml", "PROFILE.yml"):
            path = directory / name
            if not self._is_confined(path) or not path.exists():
                continue
            if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_FILE_BYTES:
                continue
            raw = path.read_text(encoding="utf-8", errors="replace")
            content = self._sanitize_text(raw)
            if content and not profile_content:
                profile_content = content
                profile_source = self._public_source(path)
            for skill_ref in self._profile_skill_refs(path, raw):
                if skill_ref not in skill_refs:
                    skill_refs.append(skill_ref)
        return profile_content, profile_source, skill_refs

    @staticmethod
    def _profile_skill_refs(path: Path, content: str) -> list[str]:
        if path.suffix.lower() not in {".yaml", ".yml"}:
            return []
        try:
            import yaml
        except ImportError:
            return []
        try:
            profile = yaml.safe_load(content)
        except (ValueError, TypeError, yaml.YAMLError):
            return []
        if not isinstance(profile, dict) or not isinstance(profile.get("skill_refs"), list):
            return []
        refs = []
        for value in profile["skill_refs"][:100]:
            name = str(value or "").strip().lower().replace("_", "-")
            if re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,127}", name) and name not in refs:
                refs.append(name)
        return refs

    def _load_skill_cards(self, skill_refs: list[str], user_id: int) -> list[dict[str, str]]:
        if not skill_refs or self._database is None or not hasattr(self._database, "fetch_one"):
            return []
        cards = []
        is_admin = self._is_admin_user(user_id)
        for name in skill_refs:
            if is_admin:
                row = self._database.fetch_one(
                    """SELECT id, name, version, description, package_digest, status, source, created_by
                       FROM skill_registry
                       WHERE name = ? AND status = 'published'
                       ORDER BY published_at DESC, id DESC LIMIT 1""",
                    (name,),
                )
            else:
                row = self._database.fetch_one(
                    """SELECT id, name, version, description, package_digest, status, source, created_by
                       FROM skill_registry
                       WHERE name = ? AND status = 'published'
                         AND (created_by = ? OR source = 'builtin')
                       ORDER BY CASE WHEN created_by = ? THEN 0 ELSE 1 END,
                                published_at DESC, id DESC LIMIT 1""",
                    (name, user_id, user_id),
                )
            if not row:
                continue
            if not isinstance(row, dict):
                try:
                    row = dict(row)
                except (TypeError, ValueError):
                    continue
            if row.get("created_by") != user_id and row.get("source") != "builtin":
                continue
            card = {
                "name": str(row.get("name") or "").strip(),
                "description": self._sanitize_text(row.get("description")),
                "version": str(row.get("version") or "").strip(),
                "package_digest": str(row.get("package_digest") or "").strip().lower(),
            }
            if not re.fullmatch(r"[a-f0-9]{64}", card["package_digest"]):
                continue
            if card["name"] and card["version"]:
                cards.append(card)
        return cards

    def _is_admin_user(self, user_id: int) -> bool:
        if self._database is None or not hasattr(self._database, "fetch_one"):
            return False
        try:
            row = self._database.fetch_one("SELECT role FROM users WHERE id = ?", (user_id,))
        except Exception:
            return False
        if row and not isinstance(row, dict):
            try:
                row = dict(row)
            except (TypeError, ValueError):
                return False
        return bool(row and row.get("role") == "admin")

    def _load_cases(self, scope: DiagnosisScope, user_id: int, symptom_type: str = "") -> list[dict[str, Any]]:
        if self._database is None or not hasattr(self._database, "fetch_all"):
            return []
        rows = self._database.fetch_all(
            """SELECT id, title, description, symptoms, root_cause, solution, severity, tags, scope_key, applicability, updated_at
               FROM diagnosis_cases
               WHERE created_by = ? AND (scope_key = ? OR applicability = 'generalized') AND status = 'published'
               ORDER BY updated_at DESC, id DESC LIMIT ?""",
            (user_id, scope.stable_key(), self._max_cases),
        )
        cases = []
        for row in rows or []:
            if not isinstance(row, dict):
                try:
                    row = dict(row)
                except (TypeError, ValueError):
                    continue
            item = {
                "case_id": int(row.get("id") or 0),
                "title": self._sanitize_text(row.get("title")),
                "description": self._sanitize_text(row.get("description")),
                "symptoms": self._safe_json_list(row.get("symptoms")),
                "root_cause": self._sanitize_text(row.get("root_cause")),
                "solution": self._sanitize_text(row.get("solution")),
                "severity": self._sanitize_text(row.get("severity")),
                "tags": self._safe_json_list(row.get("tags")),
                "relation": "similar_to",
            }
            if symptom_type and item["symptoms"] and symptom_type not in item["symptoms"]:
                continue
            item = {key: value for key, value in item.items() if value not in (None, "", [], 0)}
            if item.get("case_id") and item.get("title"):
                cases.append(item)
        return cases[: self._max_cases]

    @classmethod
    def _sanitize_text(cls, value: Any) -> str:
        if not isinstance(value, str):
            return ""
        safe_lines = []
        for line in value.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            key = stripped.split(":", 1)[0].split("=", 1)[0]
            normalized = normalize_security_key(key)
            if normalized and (normalized in _UNSAFE_KEYS or set(normalized.split("_")) & _UNSAFE_KEYS):
                continue
            lowered = stripped.casefold()
            if any(marker in lowered for marker in ("kubectl ", "arthas ", "rm -rf", "sh -c", "bash -c", "powershell", "cmd.exe")):
                continue
            cleaned = sanitize_problem_text(stripped)
            if cleaned and not any(marker in normalize_security_key(cleaned).split("_") for marker in _UNSAFE_KEYS):
                safe_lines.append(cleaned)
        return "\n".join(safe_lines)[:12000]

    @classmethod
    def _safe_json_list(cls, value: Any) -> list[str]:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                value = [value]
        if not isinstance(value, list):
            return []
        result = []
        for item in value[:50]:
            text = cls._sanitize_text(str(item))
            if text and text not in result:
                result.append(text[:300])
        return result

    def _public_source(self, path: Path) -> str:
        try:
            return path.relative_to(PROJECT_ROOT).as_posix()
        except ValueError:
            return path.relative_to(self._memory_root).as_posix()

    def _is_confined(self, path: Path) -> bool:
        root = Path(os.path.abspath(os.fspath(self._memory_root)))
        candidate = Path(os.path.abspath(os.fspath(path)))
        try:
            if os.path.commonpath([str(root), str(candidate)]) != str(root):
                return False
        except ValueError:
            return False
        current = candidate
        while True:
            if os.path.lexists(current) and current.is_symlink():
                return False
            if current == root:
                break
            if current.parent == current:
                return False
            current = current.parent
        root_real = Path(os.path.realpath(root))
        candidate_real = Path(os.path.realpath(candidate))
        try:
            return os.path.commonpath([str(root_real), str(candidate_real)]) == str(root_real)
        except ValueError:
            return False
