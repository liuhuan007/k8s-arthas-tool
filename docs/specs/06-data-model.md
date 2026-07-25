# Data Model

## Schema Authority

`models/schema.py` is the only executable and authoritative database schema.
`models/db.py` only opens database connections and calls `install_schema()`; it
does not contain independent DDL or alternate schema paths.
Schema changes must update `models/schema.py` and its contract tests together.

## Core Tables

| Domain | Tables |
|---|---|
| Identity and access | `users`, `user_clusters`, `user_namespaces`, `clusters` |
| Connections and execution | `connections`, `arthas_command_logs`, `profiler_tasks`, `task_logs`, `step_logs`, `task_logs_archive` |
| Model and agent lifecycle | `model_configs`, `agent_sessions`, `agent_events`, `agent_delegation_tasks`, `diagnosis_reports` |
| MCP and cases | `mcp_tokens`, `diagnosis_cases`, `case_matches` |
| Managed assets | `diagnosis_capabilities`, `script_templates`, `tool_packages`, `tool_package_distributions` |

## Connection Ownership

`connections.owner_user_id` is the sole persisted owner reference and points to
`users.id`. Query filters and
authorization checks use `owner_user_id`; an API that exposes a `user_id`
property must explicitly map it from `owner_user_id` at its response boundary.

## Agent Role Persistence

`agent_events.role_key` records the role associated with a lifecycle event.
`agent_delegation_tasks` persists delegated work with these fields:

`id`, `session_id`, `parent_task_id`, `role_key`, `status`, `input_json`,
`output_json`, `error_message`, `started_at`, `finished_at`, and `created_at`.

The task table references `agent_sessions` and self-references its parent task.
Its indexes are `idx_agent_delegation_tasks_session_status_created` and
`idx_agent_delegation_tasks_parent`.

## Session, Reports, and Evidence

`agent_sessions` stores the durable scope envelope in `scope_type` and
`scope_json`. `agent_events` is ordered by `(session_id, sequence_no)`.
`diagnosis_reports` versions formal reports by session. Runtime analysis is
stored in `task_logs.result_json.ai_analysis`; it is not a separate column.

## Model Configuration

`model_configs` is user-owned through `user_id`. `api_key_ciphertext` contains
Fernet authenticated ciphertext, and deployments must provide a stable
`MODEL_CONFIG_ENCRYPTION_KEY`.

## MCP Tokens

`mcp_tokens` stores a stable `scope_type` and `scope_json`, plus the allowed
tool list and expiry. The safe default tools are `arthas_get_dashboard` and
`arthas_analyze_threads`. Token responses expose derived `is_expired`; expired
or malformed tokens fail closed.

## Final-Schema Boundaries

The schema installer creates only the tables defined in `models/schema.py`.
No alternate role-task table, owner column, or parallel DDL is part of the
database contract.

Schema evolution uses explicit database reset followed by empty-database
initialization. Application startup does not convert an existing schema.

Tool package artifacts remain embedded in `tool_packages` through its file,
checksum, installation, launch, and `artifacts_json` fields. They are not a
separate persisted entity in the current model.
