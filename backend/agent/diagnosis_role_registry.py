"""Atomic, configuration-driven registry for internal roles."""

from __future__ import annotations

from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

try:
    import yaml
except ModuleNotFoundError as exc:
    yaml = None
    _YAML_IMPORT_ERROR = exc
else:
    _YAML_IMPORT_ERROR = None

from services.agent_harness.contracts import SUPPORTED_SCOPE_TYPES

from .diagnosis_role_contracts import DIAGNOSIS_ROLE_STATUSES, DiagnosisRoleDefinition


REQUIRED_PRODUCTION_ROLE_KEYS = frozenset(
    {
        "diagnosis-orchestrator-role",
        "jvm-diagnosis-role",
        "cpu-performance-role",
        "memory-oom-role",
        "gc-role",
        "thread-concurrency-role",
        "application-performance-role",
        "log-analysis-role",
        "k8s-workload-role",
        "system-resource-role",
        "inspection-role",
        "report-correlation-role",
        "knowledge-memory-role",
    }
)

DEFAULT_AGENT_CONFIG_ROOT = Path(__file__).resolve().parents[2] / "data" / "config" / "agents"
DEFAULT_DIAGNOSIS_ROLE_CONFIG_ROOT = DEFAULT_AGENT_CONFIG_ROOT / "diagnosis" / "roles"


class DiagnosisRoleConfigError(ValueError):
    """Raised when an role definition cannot be loaded safely."""


class DiagnosisRoleRegistry:
    REQUIRED_FIELDS = (
        "role_key",
        "name",
        "description",
        "domain",
        "symptom_types",
        "supported_scope_types",
        "prompt_files",
        "skill_refs",
        "mcp_tool_refs",
        "tool_refs",
        "routing_priority",
        "collaboration_policy",
        "risk_policy",
        "input_schema",
        "output_schema",
        "version",
        "status",
    )

    def __init__(self, prompt_root: Path | None = None) -> None:
        self._definitions: dict[str, DiagnosisRoleDefinition] = {}
        self._source_paths: dict[str, Path] = {}
        self._config_root: Path | None = None
        self._configured_prompt_root = (
            Path(prompt_root).resolve() if prompt_root is not None else None
        )
        self._prompt_root: Path | None = None

    @property
    def config_root(self) -> Path | None:
        return self._config_root

    @property
    def prompt_root(self) -> Path | None:
        return self._prompt_root

    def load_directory(self, path: Path) -> None:
        config_root = Path(path).resolve()
        if not config_root.is_dir():
            raise DiagnosisRoleConfigError(f"Diagnosis Role config directory does not exist: {path}")
        prompt_root = self._configured_prompt_root or config_root
        if not prompt_root.is_dir():
            raise DiagnosisRoleConfigError(
                f"Diagnosis Role prompt directory does not exist: {prompt_root}"
            )

        definitions: dict[str, DiagnosisRoleDefinition] = {}
        source_paths: dict[str, Path] = {}
        for yaml_path in sorted(config_root.rglob("*.yaml"), key=lambda item: item.as_posix()):
            data = self._load_yaml(yaml_path)
            definition = self._validate_definition(data, yaml_path, prompt_root)
            previous_path = source_paths.get(definition.role_key)
            if previous_path is not None:
                raise DiagnosisRoleConfigError(
                    f"{yaml_path}: duplicate role_key '{definition.role_key}' "
                    f"already defined in {previous_path}"
                )
            definitions[definition.role_key] = definition
            source_paths[definition.role_key] = yaml_path

        self._definitions = definitions
        self._source_paths = source_paths
        self._config_root = config_root
        self._prompt_root = prompt_root

    def get(self, role_key: str) -> DiagnosisRoleDefinition | None:
        return self._definitions.get(role_key)

    def get_published(self, role_key: str) -> DiagnosisRoleDefinition | None:
        definition = self.get(role_key)
        if definition is None or definition.status != "published":
            return None
        return definition

    def list_all(self) -> list[DiagnosisRoleDefinition]:
        return [self._definitions[key] for key in sorted(self._definitions)]

    def list_published(self) -> list[DiagnosisRoleDefinition]:
        return [definition for definition in self.list_all() if definition.status == "published"]

    def validate_published_set(self, expected_keys) -> None:
        expected = set(expected_keys)
        if not expected:
            raise DiagnosisRoleConfigError("Expected production role key set must not be empty")

        configured = set(self._definitions)
        published = {
            role_key
            for role_key, definition in self._definitions.items()
            if definition.status == "published"
        }
        missing = sorted(expected - published)
        unexpected = sorted(configured - expected)
        unpublished = sorted((configured & expected) - published)
        if not missing and not unexpected and not unpublished and configured == expected:
            return

        details = []
        if missing:
            details.append(f"missing: {', '.join(missing)}")
        if unexpected:
            details.append(f"unexpected: {', '.join(unexpected)}")
        if unpublished:
            details.append(f"not published: {', '.join(unpublished)}")
        raise DiagnosisRoleConfigError(
            "Production role configuration must contain exactly "
            f"{len(expected)} published role keys ({'; '.join(details)})"
        )

    def list_published_metadata(self) -> list[dict[str, Any]]:
        return [definition.to_dict() for definition in self.list_published()]

    def list_agents(self) -> list[dict[str, Any]]:
        return [
            {
                "name": definition.role_key,
                "display_name": definition.name,
                "role_key": definition.role_key,
                "description": definition.description,
                "deprecated": True,
            }
            for definition in self.list_published()
        ]

    @property
    def names(self) -> list[str]:
        return [definition.role_key for definition in self.list_published()]

    def read_prompt_files(self, role: DiagnosisRoleDefinition) -> list[tuple[str, str]]:
        if self._prompt_root is None:
            raise DiagnosisRoleConfigError("Diagnosis Role registry has not loaded a config directory")
        prompts = []
        for prompt_file in role.prompt_files:
            resolved = self._resolve_prompt_path(
                self._prompt_root,
                prompt_file,
                self._source_paths.get(role.role_key),
            )
            prompts.append((prompt_file, resolved.read_text(encoding="utf-8")))
        return prompts

    @staticmethod
    def _load_yaml(yaml_path: Path) -> Any:
        if yaml is None:
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: PyYAML>=6 is required to load role YAML configuration"
            ) from _YAML_IMPORT_ERROR
        try:
            text = yaml_path.read_text(encoding="utf-8")
            return yaml.safe_load(text)
        except Exception as exc:
            raise DiagnosisRoleConfigError(f"{yaml_path}: invalid YAML: {exc}") from exc

    def _validate_definition(
        self,
        data: Any,
        yaml_path: Path,
        config_root: Path,
    ) -> DiagnosisRoleDefinition:
        if not isinstance(data, dict):
            raise DiagnosisRoleConfigError(f"{yaml_path}: role definition must be an object")
        for field_name in self.REQUIRED_FIELDS:
            if field_name not in data:
                raise DiagnosisRoleConfigError(f"{yaml_path}: missing required field '{field_name}'")

        strings = {
            field_name: self._require_string(data, field_name, yaml_path)
            for field_name in ("role_key", "name", "description", "domain", "version", "status")
        }
        if strings["status"] not in DIAGNOSIS_ROLE_STATUSES:
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field 'status' has unsupported value '{strings['status']}'"
            )

        list_fields = {
            field_name: self._require_string_list(data, field_name, yaml_path)
            for field_name in (
                "symptom_types",
                "supported_scope_types",
                "prompt_files",
                "skill_refs",
                "mcp_tool_refs",
                "tool_refs",
                "scenes",
                "tags",
            )
            if field_name in data or field_name in self.REQUIRED_FIELDS
        }
        invalid_scope_types = sorted(
            set(list_fields["supported_scope_types"]) - SUPPORTED_SCOPE_TYPES
        )
        if invalid_scope_types:
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field 'supported_scope_types' contains unsupported "
                f"scope type '{invalid_scope_types[0]}'"
            )

        routing_priority = data["routing_priority"]
        if isinstance(routing_priority, bool) or not isinstance(routing_priority, int):
            raise DiagnosisRoleConfigError(f"{yaml_path}: field 'routing_priority' must be an integer")

        collaboration_policy = self._require_object(data, "collaboration_policy", yaml_path)
        risk_policy = self._validate_risk_policy(data, yaml_path)
        input_schema = self._validate_schema(data, "input_schema", yaml_path)
        output_schema = self._validate_schema(data, "output_schema", yaml_path)

        for prompt_file in list_fields["prompt_files"]:
            self._resolve_prompt_path(config_root, prompt_file, yaml_path)

        return DiagnosisRoleDefinition(
            role_key=strings["role_key"],
            name=strings["name"],
            description=strings["description"],
            domain=strings["domain"].strip().lower(),
            symptom_types=tuple(item.lower() for item in list_fields["symptom_types"]),
            supported_scope_types=tuple(
                item.lower() for item in list_fields["supported_scope_types"]
            ),
            prompt_files=tuple(list_fields["prompt_files"]),
            skill_refs=tuple(list_fields["skill_refs"]),
            mcp_tool_refs=tuple(list_fields["mcp_tool_refs"]),
            tool_refs=tuple(list_fields["tool_refs"]),
            routing_priority=routing_priority,
            collaboration_policy=dict(collaboration_policy),
            risk_policy=dict(risk_policy),
            input_schema=dict(input_schema),
            output_schema=dict(output_schema),
            version=strings["version"],
            status=strings["status"],
            scenes=tuple(item.lower() for item in list_fields.get("scenes", [])),
            tags=tuple(item.lower() for item in list_fields.get("tags", [])),
        )

    @staticmethod
    def _require_string(data: dict, field_name: str, yaml_path: Path) -> str:
        value = data.get(field_name)
        if not isinstance(value, str) or not value.strip():
            raise DiagnosisRoleConfigError(f"{yaml_path}: field '{field_name}' must be a non-empty string")
        return value.strip()

    @staticmethod
    def _require_string_list(data: dict, field_name: str, yaml_path: Path) -> list[str]:
        value = data.get(field_name, [])
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item.strip() for item in value
        ):
            raise DiagnosisRoleConfigError(f"{yaml_path}: field '{field_name}' must be an array of strings")
        normalized = [item.strip() for item in value]
        if len(normalized) != len(set(normalized)):
            raise DiagnosisRoleConfigError(f"{yaml_path}: field '{field_name}' contains duplicates")
        return normalized

    @staticmethod
    def _require_object(data: dict, field_name: str, yaml_path: Path) -> dict:
        value = data.get(field_name)
        if not isinstance(value, dict):
            raise DiagnosisRoleConfigError(f"{yaml_path}: field '{field_name}' must be an object")
        return value

    def _validate_risk_policy(self, data: dict, yaml_path: Path) -> dict:
        policy = self._require_object(data, "risk_policy", yaml_path)
        if policy.get("default_level") not in {"low", "medium", "high"}:
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field 'risk_policy.default_level' must be low, medium, or high"
            )
        if policy.get("direct_execution") not in {False, "forbidden"}:
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field 'risk_policy.direct_execution' must be forbidden"
            )
        if policy.get("requires_safety_gate") is not True:
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field 'risk_policy.requires_safety_gate' must be true"
            )
        return policy

    def _validate_schema(self, data: dict, field_name: str, yaml_path: Path) -> dict:
        schema = self._require_object(data, field_name, yaml_path)
        if schema.get("type", "object") != "object":
            raise DiagnosisRoleConfigError(f"{yaml_path}: field '{field_name}.type' must be object")
        self._validate_schema_node(schema, field_name, yaml_path)
        return schema

    def _validate_schema_node(
        self,
        schema: Any,
        field_path: str,
        yaml_path: Path,
    ) -> None:
        if not isinstance(schema, dict):
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field '{field_path}' must be an object schema"
            )

        schema_type = schema.get("type")
        valid_types = {"object", "array", "string", "number", "integer", "boolean", "null"}
        if schema_type is not None:
            if isinstance(schema_type, str):
                if schema_type not in valid_types:
                    raise DiagnosisRoleConfigError(
                        f"{yaml_path}: field '{field_path}.type' has unsupported value "
                        f"'{schema_type}'"
                    )
            elif isinstance(schema_type, list):
                if (
                    not schema_type
                    or any(not isinstance(item, str) or item not in valid_types for item in schema_type)
                    or len(schema_type) != len(set(schema_type))
                ):
                    raise DiagnosisRoleConfigError(
                        f"{yaml_path}: field '{field_path}.type' must contain unique JSON types"
                    )
            else:
                raise DiagnosisRoleConfigError(
                    f"{yaml_path}: field '{field_path}.type' must be a string or array"
                )

        properties = schema.get("properties", {})
        if not isinstance(properties, dict):
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field '{field_path}.properties' must be an object"
            )
        for property_name, property_schema in properties.items():
            if not isinstance(property_name, str):
                raise DiagnosisRoleConfigError(
                    f"{yaml_path}: field '{field_path}.properties' keys must be strings"
                )
            self._validate_schema_node(
                property_schema,
                f"{field_path}.properties.{property_name}",
                yaml_path,
            )

        required = schema.get("required", [])
        if (
            not isinstance(required, list)
            or any(not isinstance(item, str) or not item for item in required)
            or len(required) != len(set(required))
        ):
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field '{field_path}.required' must be an array of unique strings"
            )
        missing_required = [item for item in required if item not in properties]
        if missing_required:
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field '{field_path}.required' references undefined property "
                f"'{missing_required[0]}'"
            )

        additional = schema.get("additionalProperties", True)
        if not isinstance(additional, (bool, dict)):
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field '{field_path}.additionalProperties' must be boolean "
                "or an object schema"
            )
        if isinstance(additional, dict):
            self._validate_schema_node(
                additional,
                f"{field_path}.additionalProperties",
                yaml_path,
            )

        self._validate_schema_mapping(schema, "patternProperties", field_path, yaml_path)
        self._validate_schema_mapping(schema, "$defs", field_path, yaml_path)
        self._validate_schema_mapping(schema, "definitions", field_path, yaml_path)
        self._validate_schema_mapping(schema, "dependentSchemas", field_path, yaml_path)

        for keyword in ("items", "contains", "not", "if", "then", "else", "propertyNames"):
            if keyword in schema:
                self._validate_schema_node(
                    schema[keyword],
                    f"{field_path}.{keyword}",
                    yaml_path,
                )

        for keyword in ("allOf", "anyOf", "oneOf", "prefixItems"):
            if keyword not in schema:
                continue
            variants = schema[keyword]
            if not isinstance(variants, list) or not variants:
                raise DiagnosisRoleConfigError(
                    f"{yaml_path}: field '{field_path}.{keyword}' must be a non-empty array"
                )
            for index, variant in enumerate(variants):
                self._validate_schema_node(
                    variant,
                    f"{field_path}.{keyword}[{index}]",
                    yaml_path,
                )

    def _validate_schema_mapping(
        self,
        schema: dict,
        keyword: str,
        field_path: str,
        yaml_path: Path,
    ) -> None:
        if keyword not in schema:
            return
        mapping = schema[keyword]
        if not isinstance(mapping, dict):
            raise DiagnosisRoleConfigError(
                f"{yaml_path}: field '{field_path}.{keyword}' must be an object"
            )
        for name, child_schema in mapping.items():
            if not isinstance(name, str):
                raise DiagnosisRoleConfigError(
                    f"{yaml_path}: field '{field_path}.{keyword}' keys must be strings"
                )
            self._validate_schema_node(
                child_schema,
                f"{field_path}.{keyword}.{name}",
                yaml_path,
            )

    @staticmethod
    def _resolve_prompt_path(
        config_root: Path,
        prompt_file: str,
        yaml_path: Path | None,
    ) -> Path:
        label = str(yaml_path) if yaml_path else "<registry>"
        raw_path = Path(prompt_file)
        windows_path = PureWindowsPath(prompt_file)
        posix_path = PurePosixPath(prompt_file)
        if (
            raw_path.is_absolute()
            or windows_path.anchor
            or windows_path.root
            or posix_path.anchor
            or posix_path.root
        ):
            raise DiagnosisRoleConfigError(
                f"{label}: prompt path '{prompt_file}' must be relative to {config_root}"
            )
        if ".." in raw_path.parts:
            raise DiagnosisRoleConfigError(
                f"{label}: prompt path '{prompt_file}' must not contain '..' components"
            )
        try:
            resolved = (config_root / raw_path).resolve(strict=True)
        except OSError as exc:
            raise DiagnosisRoleConfigError(
                f"{label}: prompt path '{prompt_file}' does not exist: {exc}"
            ) from exc
        try:
            resolved.relative_to(config_root)
        except ValueError as exc:
            raise DiagnosisRoleConfigError(
                f"{label}: prompt path '{prompt_file}' resolves outside config root {config_root}"
            ) from exc
        if not resolved.is_file():
            raise DiagnosisRoleConfigError(
                f"{label}: prompt path '{prompt_file}' must resolve to a regular file"
            )
        return resolved


_default_registry: DiagnosisRoleRegistry | None = None


def create_default_diagnosis_role_registry(
    config_root: Path | None = None,
    prompt_root: Path | None = None,
) -> DiagnosisRoleRegistry:
    selected_config_root = (
        Path(config_root) if config_root is not None else DEFAULT_DIAGNOSIS_ROLE_CONFIG_ROOT
    )
    selected_prompt_root = (
        Path(prompt_root)
        if prompt_root is not None
        else DEFAULT_AGENT_CONFIG_ROOT if config_root is None else selected_config_root
    )
    registry = DiagnosisRoleRegistry(prompt_root=selected_prompt_root)
    registry.load_directory(selected_config_root)
    registry.validate_published_set(REQUIRED_PRODUCTION_ROLE_KEYS)
    return registry


def get_default_diagnosis_role_registry() -> DiagnosisRoleRegistry:
    global _default_registry
    if _default_registry is None:
        _default_registry = create_default_diagnosis_role_registry()
    return _default_registry
