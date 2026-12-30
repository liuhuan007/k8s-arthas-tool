# Database Schema Reference

## Authority

The sole database schema authority is [`models/schema.py`](../../models/schema.py). It defines the full
fresh-database table, index, and seed contract through `install_schema()`.
[`models/db.py`](../../models/db.py) must not define a second schema or alternate schema path.

## Authoritative Domains

| Domain | Tables |
|---|---|
| Accounts | `users`, `user_clusters`, `user_namespaces`, `clusters` |
| Connections | `connections`, `arthas_command_logs`, `profiler_tasks` |
| Agent diagnosis | `model_configs`, `agent_sessions`, `agent_events`, `agent_delegation_tasks`, `diagnosis_reports` |
| Controlled execution | `task_definitions`, `task_schedules`, `task_logs`, `step_logs`, `task_logs_archive` |
| MCP and knowledge | `mcp_tokens`, `diagnosis_cases`, `case_matches` |
| Tool assets | `skill_registry`, `diagnosis_capabilities`, `script_templates`, `tool_packages`, `tool_package_distributions` |

`skill_registry` stores only the Skill package index and publication mapping.
Complete standard packages remain file-authoritative under
`data/skills/<normalized-name>/<version>/`. The package columns are
`package_path`, `entrypoint_path`, `package_manifest_json`, and
`package_digest`; the digest covers every relative path and file byte in the
package. `entrypoint_path` is always `SKILL.md`, and `package_path` is relative
to `data/skills/` rather than an absolute host path.
Publication additionally uses `capability_id`, `evidence_expectations_json`,
and `published_at`. No `service_skill_bindings` table is created;
`PROFILE.yaml.skill_refs` remains the service binding authority.

## Connections

`connections.owner_user_id` is the only ownership field and references
`users.id`. Consumers must
filter by `owner_user_id`; response models that retain a `user_id` name map it
explicitly from the owner field.

## Agent Contracts

`agent_events` uses `role_key`. Delegated role work is stored only in
`agent_delegation_tasks` with `role_key`, parent-task self-reference, and the
indexes `idx_agent_delegation_tasks_session_status_created` and
`idx_agent_delegation_tasks_parent`.

`agent_sessions.scope_json` is the stable diagnosis scope. `diagnosis_reports`
is versioned per session. Analysis attached to a run belongs in
`task_logs.result_json.ai_analysis`.

## Run and Archive Contract

`task_logs.id` is the only database run identifier. API payloads, Evidence,
reports, cases, and memory references expose the same value as `run_id`; a
separate `run_id` column is prohibited.

`task_logs_archive` mirrors the business columns of `task_logs` and adds only
`archived_at`. Finished rows are copied into the archive table and then removed
from `task_logs`. The active table does not use an `is_archived` flag.

Execution output is file-backed. `RunLogStore` writes the complete stream to
`data/task-logs/{run_id}/execution.log`, while the database stores the relative
`log_path` value `{run_id}/execution.log`. `result_json` contains only bounded
summaries, artifact references, and the log reference. Do not persist
`run_type`, `stdout`, `stderr`, `work_dir`, `is_archived`, or per-row retention
fields in `task_logs`.

## Security and MCP

`model_configs.api_key_ciphertext` uses Fernet authenticated ciphertext and
requires `MODEL_CONFIG_ENCRYPTION_KEY`. `mcp_tokens` stores `scope_json`, an
allowlist, and expiry state. The safe tools are `arthas_get_dashboard` and
`arthas_analyze_threads`; public token metadata includes `is_expired` and
invalid or expired tokens fail closed.

## Maintenance Rule

To change the schema, update [`models/schema.py`](../../models/schema.py) and its tests. Do not introduce
parallel DDL, alternate role tables, or alternate owner fields in application
code or documentation.

Schema changes are delivered by resetting the SQLite file and initializing an
empty database. Runtime modules do not migrate existing databases.

`tool_packages` stores package metadata and the current single-table artifact
fields, including file path, SHA-256, install path, launch command, and
`artifacts_json`. There is no separate artifact table in the authoritative
schema.
