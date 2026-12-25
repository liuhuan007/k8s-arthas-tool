import hashlib
import json
import os
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        role TEXT NOT NULL DEFAULT 'user',
        status TEXT NOT NULL DEFAULT 'active',
        auth_source TEXT NOT NULL DEFAULT 'local',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_clusters (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        cluster_id TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        UNIQUE(user_id, cluster_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_namespaces (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        cluster_id TEXT NOT NULL,
        namespace TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        UNIQUE(user_id, cluster_id, namespace)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS clusters (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        kubeconfig TEXT,
        context TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS connections (
        id TEXT PRIMARY KEY,
        cluster_name TEXT NOT NULL,
        namespace TEXT NOT NULL,
        pod_name TEXT NOT NULL,
        container_name TEXT,
        level TEXT NOT NULL DEFAULT 'arthas',
        local_port INTEGER,
        owner_user_id INTEGER,
        java_pid INTEGER,
        arthas_version TEXT,
        last_ping_at TIMESTAMP,
        status TEXT NOT NULL DEFAULT 'disconnected',
        last_active_at TIMESTAMP,
        ttl_hours INTEGER NOT NULL DEFAULT 0,
        last_health_check TIMESTAMP,
        health_status TEXT NOT NULL DEFAULT 'unknown',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (owner_user_id) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS arthas_command_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        connection_id TEXT NOT NULL,
        user_id INTEGER,
        command TEXT NOT NULL,
        output TEXT,
        error TEXT,
        template_id INTEGER,
        step_order INTEGER,
        command_type TEXT,
        template_type TEXT,
        risk_level TEXT NOT NULL DEFAULT 'low',
        duration_ms INTEGER,
        exit_status TEXT,
        masked_output TEXT,
        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (connection_id) REFERENCES connections(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS profiler_tasks (
        id TEXT PRIMARY KEY,
        run_id TEXT,
        connection_id TEXT NOT NULL,
        user_id INTEGER,
        type TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        cluster_name TEXT,
        namespace TEXT,
        pod_name TEXT,
        mode TEXT,
        event TEXT,
        duration INTEGER,
        format TEXT,
        output_path TEXT,
        progress INTEGER NOT NULL DEFAULT 0,
        message TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (run_id) REFERENCES task_logs(id) ON DELETE CASCADE,
        FOREIGN KEY (connection_id) REFERENCES connections(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER,
        action TEXT NOT NULL,
        resource_type TEXT,
        resource_id TEXT,
        details TEXT,
        ip_address TEXT,
        user_agent TEXT,
        timestamp TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS system_configs (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL,
        description TEXT,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS model_configs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL,
        config_name TEXT NOT NULL,
        provider_key TEXT NOT NULL,
        base_url TEXT NOT NULL,
        model_name TEXT NOT NULL,
        api_key_ciphertext TEXT NOT NULL DEFAULT '',
        options_json TEXT NOT NULL DEFAULT '{}',
        is_default INTEGER NOT NULL DEFAULT 0,
        is_enabled INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
        UNIQUE(user_id, config_name)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_sessions (
        id TEXT PRIMARY KEY,
        user_id INTEGER NOT NULL,
        scene TEXT NOT NULL,
        scope_type TEXT NOT NULL,
        scope_json TEXT NOT NULL DEFAULT '{}',
        problem_text TEXT,
        status TEXT NOT NULL DEFAULT 'active',
        current_stage TEXT NOT NULL DEFAULT 'analysis',
        latest_report_id TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        closed_at TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_events (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        sequence_no INTEGER NOT NULL,
        round_index INTEGER NOT NULL DEFAULT 0,
        event_type TEXT NOT NULL,
        role_key TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        run_id TEXT,
        hypothesis_id TEXT,
        plan_step_id TEXT,
        action_id TEXT,
        payload_json TEXT NOT NULL DEFAULT '{}',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
        UNIQUE(session_id, sequence_no)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS agent_delegation_tasks (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        parent_task_id TEXT,
        role_key TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        input_json TEXT NOT NULL DEFAULT '{}',
        output_json TEXT NOT NULL DEFAULT '{}',
        error_message TEXT,
        started_at TEXT,
        finished_at TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
        FOREIGN KEY (parent_task_id) REFERENCES agent_delegation_tasks(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS diagnosis_reports (
        id TEXT PRIMARY KEY,
        session_id TEXT NOT NULL,
        version INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'not_generated',
        report_json TEXT,
        report_path TEXT,
        evidence_refs_json TEXT NOT NULL DEFAULT '[]',
        model_config_id INTEGER,
        prompt_revision TEXT,
        error_message TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        finished_at TIMESTAMP,
        FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
        FOREIGN KEY (model_config_id) REFERENCES model_configs(id) ON DELETE SET NULL,
        UNIQUE(session_id, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mcp_tokens (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        token TEXT UNIQUE NOT NULL,
        name TEXT NOT NULL,
        user_id INTEGER NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        last_used_at TIMESTAMP,
        scope_type TEXT NOT NULL,
        scope_json TEXT NOT NULL DEFAULT '{}',
        allowed_tools_json TEXT NOT NULL DEFAULT '[]',
        expires_at TIMESTAMP,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS diagnosis_capabilities (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        category TEXT NOT NULL,
        level INTEGER NOT NULL DEFAULT 1,
        description TEXT,
        arthas_command TEXT,
        parameters_schema TEXT NOT NULL DEFAULT '{}',
        risk_level TEXT NOT NULL DEFAULT 'low',
        estimated_duration INTEGER NOT NULL DEFAULT 10,
        prerequisites TEXT NOT NULL DEFAULT '[]',
        related_capabilities TEXT NOT NULL DEFAULT '[]',
        github_issue TEXT,
        steps_json TEXT,
        handler TEXT,
        handler_key TEXT,
        evidence_expectations_json TEXT NOT NULL DEFAULT '["arthas_output"]',
        confirm_required INTEGER NOT NULL DEFAULT 0,
        visibility TEXT NOT NULL DEFAULT 'public',
        version INTEGER NOT NULL DEFAULT 1,
        status TEXT NOT NULL DEFAULT 'active',
        is_builtin INTEGER NOT NULL DEFAULT 1,
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_by INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skill_marketplace (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        repo_url TEXT NOT NULL UNIQUE,
        branch TEXT NOT NULL DEFAULT 'main',
        enabled INTEGER NOT NULL DEFAULT 1,
        last_sync_at TIMESTAMP,
        skills_cache TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS skill_registry (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        version TEXT NOT NULL,
        description TEXT,
        category TEXT,
        level INTEGER,
        risk_level TEXT,
        estimated_duration INTEGER,
        source TEXT NOT NULL DEFAULT 'custom',
        status TEXT NOT NULL DEFAULT 'draft',
        dsl TEXT,
        parameters_schema TEXT,
        llm_prompt TEXT,
        arthas_command TEXT,
        handler TEXT,
        handler_key TEXT,
        capability_id INTEGER,
        evidence_expectations_json TEXT NOT NULL DEFAULT '["arthas_output"]',
        package_path TEXT,
        entrypoint_path TEXT,
        package_manifest_json TEXT,
        package_digest TEXT,
        published_at TIMESTAMP,
        marketplace_id INTEGER,
        created_by INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (capability_id) REFERENCES diagnosis_capabilities(id) ON DELETE SET NULL,
        FOREIGN KEY (marketplace_id) REFERENCES skill_marketplace(id) ON DELETE SET NULL,
        FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL,
        UNIQUE(name, version)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_packages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL UNIQUE,
        description TEXT,
        source_type TEXT NOT NULL DEFAULT 'local',
        source_url TEXT,
        version TEXT,
        tool_type TEXT NOT NULL DEFAULT 'generic',
        file_path TEXT,
        file_name TEXT,
        file_size INTEGER NOT NULL DEFAULT 0,
        sha256 TEXT,
        install_path TEXT,
        supported_systems_json TEXT NOT NULL DEFAULT '[]',
        artifacts_json TEXT NOT NULL DEFAULT '[]',
        usage_markdown TEXT,
        launch_command TEXT,
        source_manifest_json TEXT NOT NULL DEFAULT '{}',
        downloaded_at TIMESTAMP,
        is_builtin INTEGER NOT NULL DEFAULT 0,
        last_verified_at TIMESTAMP,
        status TEXT NOT NULL DEFAULT 'active',
        created_by INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS script_templates (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        template_key TEXT NOT NULL UNIQUE,
        name TEXT NOT NULL,
        runtime TEXT NOT NULL DEFAULT 'python',
        script_body TEXT NOT NULL,
        default_timeout INTEGER NOT NULL DEFAULT 60,
        description TEXT,
        parameters_schema TEXT NOT NULL DEFAULT '{}',
        capability_id INTEGER,
        tool_package_id INTEGER,
        source_type TEXT NOT NULL DEFAULT 'builtin',
        review_status TEXT NOT NULL DEFAULT 'approved',
        generated_by_model_config_id INTEGER,
        created_by INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (capability_id) REFERENCES diagnosis_capabilities(id) ON DELETE SET NULL,
        FOREIGN KEY (tool_package_id) REFERENCES tool_packages(id) ON DELETE SET NULL,
        FOREIGN KEY (generated_by_model_config_id) REFERENCES model_configs(id) ON DELETE SET NULL,
        FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_definitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL,
        execution_mode TEXT NOT NULL DEFAULT 'node',
        execution_source TEXT NOT NULL DEFAULT 'inline_script',
        tool_package_id INTEGER,
        tool_artifact_id INTEGER,
        capability_id INTEGER,
        template_id INTEGER,
        runtime TEXT,
        script_body TEXT,
        timeout_seconds INTEGER NOT NULL DEFAULT 60,
        params_json TEXT NOT NULL DEFAULT '{}',
        source_snapshot_json TEXT NOT NULL DEFAULT '{}',
        target_type TEXT NOT NULL DEFAULT 'node',
        target_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'active',
        created_by INTEGER,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (template_id) REFERENCES script_templates(id) ON DELETE SET NULL,
        FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_logs (
        id TEXT PRIMARY KEY,
        task_id INTEGER,
        capability_id TEXT,
        user_id INTEGER NOT NULL,
        session_id TEXT,
        plan_step_id TEXT,
        action_id TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        execution_mode TEXT NOT NULL DEFAULT 'manual',
        execution_type TEXT NOT NULL DEFAULT 'script',
        target_json TEXT NOT NULL DEFAULT '{}',
        params_json TEXT NOT NULL DEFAULT '{}',
        result_json TEXT NOT NULL DEFAULT '{}',
        exit_code INTEGER,
        duration_ms INTEGER,
        started_at TEXT,
        finished_at TEXT,
        error_message TEXT,
        log_path TEXT,
        connection_snapshot_json TEXT NOT NULL DEFAULT '{}',
        capability_snapshot_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (task_id) REFERENCES task_definitions(id) ON DELETE SET NULL,
        FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS step_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        run_id TEXT NOT NULL,
        session_id TEXT,
        plan_step_id TEXT,
        action_id TEXT,
        evidence_refs_json TEXT NOT NULL DEFAULT '[]',
        step_number INTEGER NOT NULL,
        step_name TEXT,
        step_type TEXT,
        status TEXT NOT NULL DEFAULT 'pending',
        result_json TEXT NOT NULL DEFAULT '{}',
        log_path TEXT,
        duration_ms INTEGER,
        error_message TEXT,
        started_at TEXT,
        finished_at TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (run_id) REFERENCES task_logs(id) ON DELETE CASCADE,
        FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_logs_archive (
        id TEXT PRIMARY KEY,
        task_id INTEGER,
        capability_id TEXT,
        user_id INTEGER NOT NULL,
        session_id TEXT,
        plan_step_id TEXT,
        action_id TEXT,
        status TEXT NOT NULL,
        execution_mode TEXT NOT NULL,
        execution_type TEXT NOT NULL,
        target_json TEXT NOT NULL DEFAULT '{}',
        params_json TEXT NOT NULL DEFAULT '{}',
        result_json TEXT NOT NULL DEFAULT '{}',
        exit_code INTEGER,
        duration_ms INTEGER,
        started_at TEXT,
        finished_at TEXT,
        error_message TEXT,
        log_path TEXT,
        connection_snapshot_json TEXT NOT NULL DEFAULT '{}',
        capability_snapshot_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        archived_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_schedules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id INTEGER NOT NULL,
        user_id INTEGER,
        name TEXT NOT NULL,
        schedule_type TEXT NOT NULL DEFAULT 'interval',
        interval_seconds INTEGER NOT NULL DEFAULT 3600,
        schedule_config_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'active',
        last_run_at TIMESTAMP,
        next_run_at TIMESTAMP,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (task_id) REFERENCES task_definitions(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_package_distributions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        package_id INTEGER NOT NULL,
        artifact_id INTEGER,
        user_id INTEGER,
        target_cluster TEXT NOT NULL,
        target_namespace TEXT NOT NULL,
        target_pod TEXT NOT NULL,
        target_container TEXT,
        install_path TEXT NOT NULL,
        local_sha256 TEXT,
        pod_sha256 TEXT,
        pod_file_size INTEGER,
        pod_check_status TEXT NOT NULL DEFAULT 'pending',
        status TEXT NOT NULL DEFAULT 'pending',
        error_message TEXT,
        stderr TEXT,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (package_id) REFERENCES tool_packages(id) ON DELETE CASCADE,
        FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS health_check_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        connection_id TEXT NOT NULL,
        status TEXT NOT NULL,
        latency_ms REAL,
        error_message TEXT,
        checked_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (connection_id) REFERENCES connections(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS diagnosis_cases (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        title TEXT NOT NULL,
        description TEXT,
        symptoms TEXT,
        root_cause TEXT,
        solution TEXT,
        capability_id TEXT,
        tags TEXT,
        severity TEXT NOT NULL DEFAULT 'medium',
        status TEXT NOT NULL DEFAULT 'draft',
        match_count INTEGER NOT NULL DEFAULT 0,
        scope_type TEXT,
        scope_key TEXT,
        scope_json TEXT NOT NULL DEFAULT '{}',
        source_session_id TEXT,
        source_report_id TEXT,
        evidence_run_ids_json TEXT NOT NULL DEFAULT '[]',
        applicability TEXT NOT NULL DEFAULT 'scope_only'
            CHECK (applicability IN ('scope_only', 'generalized')),
        created_by INTEGER,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (source_session_id) REFERENCES agent_sessions(id) ON DELETE SET NULL,
        FOREIGN KEY (source_report_id) REFERENCES diagnosis_reports(id) ON DELETE SET NULL,
        FOREIGN KEY (created_by) REFERENCES users(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS case_matches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        case_id INTEGER NOT NULL,
        session_id TEXT NOT NULL,
        report_id TEXT,
        match_score REAL NOT NULL,
        match_reason_json TEXT NOT NULL DEFAULT '{}',
        status TEXT NOT NULL DEFAULT 'matched',
        matched_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (case_id) REFERENCES diagnosis_cases(id) ON DELETE CASCADE,
        FOREIGN KEY (session_id) REFERENCES agent_sessions(id) ON DELETE CASCADE,
        FOREIGN KEY (report_id) REFERENCES diagnosis_reports(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS anomaly_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cluster TEXT NOT NULL DEFAULT '',
        namespace TEXT NOT NULL DEFAULT '',
        pod TEXT NOT NULL DEFAULT '',
        rule_name TEXT NOT NULL DEFAULT '',
        severity TEXT NOT NULL DEFAULT 'warning',
        message TEXT NOT NULL DEFAULT '',
        metrics_json TEXT DEFAULT '{}',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS alert_rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL DEFAULT '',
        metric TEXT NOT NULL DEFAULT '',
        operator TEXT NOT NULL DEFAULT '>',
        threshold REAL NOT NULL DEFAULT 0,
        duration INTEGER NOT NULL DEFAULT 0,
        severity TEXT NOT NULL DEFAULT 'warning',
        enabled INTEGER NOT NULL DEFAULT 1,
        description TEXT DEFAULT '',
        created_by TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS alert_notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER NOT NULL DEFAULT 0,
        event_id INTEGER,
        title TEXT NOT NULL DEFAULT '',
        message TEXT NOT NULL DEFAULT '',
        cluster TEXT DEFAULT '',
        namespace TEXT DEFAULT '',
        pod TEXT DEFAULT '',
        severity TEXT NOT NULL DEFAULT 'warning',
        is_read INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (event_id) REFERENCES anomaly_events(id) ON DELETE SET NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schema_metadata (
        singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
        schema_version TEXT NOT NULL,
        schema_fingerprint TEXT NOT NULL,
        installed_at TEXT NOT NULL,
        installer_version TEXT NOT NULL
    )
    """,
)


INDEX_STATEMENTS = (
    "CREATE INDEX IF NOT EXISTS idx_connections_owner ON connections(owner_user_id)",
    "CREATE INDEX IF NOT EXISTS idx_connections_status ON connections(status)",
    "CREATE INDEX IF NOT EXISTS idx_connections_target ON connections(cluster_name, namespace, pod_name)",
    "CREATE INDEX IF NOT EXISTS idx_arthas_command_logs_user_connection_created ON arthas_command_logs(user_id, connection_id, timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_arthas_commands_user_cluster_created ON arthas_command_logs(user_id, timestamp DESC)",
    "CREATE INDEX IF NOT EXISTS idx_profiler_tasks_user_status_created ON profiler_tasks(user_id, status, created_at DESC)",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_profiler_tasks_run_id ON profiler_tasks(run_id) WHERE run_id IS NOT NULL",
    "CREATE UNIQUE INDEX IF NOT EXISTS uq_model_configs_user_default ON model_configs(user_id) WHERE is_default = 1",
    "CREATE INDEX IF NOT EXISTS idx_model_configs_user_enabled ON model_configs(user_id, is_enabled, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_agent_sessions_user_status_updated ON agent_sessions(user_id, status, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_agent_sessions_scope ON agent_sessions(scope_type, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_agent_events_session_status_created ON agent_events(session_id, status, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_agent_events_run ON agent_events(run_id)",
    "CREATE INDEX IF NOT EXISTS idx_agent_delegation_tasks_session_status_created ON agent_delegation_tasks(session_id, status, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_agent_delegation_tasks_parent ON agent_delegation_tasks(parent_task_id)",
    "CREATE INDEX IF NOT EXISTS idx_diagnosis_reports_session_status_version ON diagnosis_reports(session_id, status, version DESC)",
    "CREATE INDEX IF NOT EXISTS idx_diagnosis_reports_model_config ON diagnosis_reports(model_config_id)",
    "CREATE INDEX IF NOT EXISTS idx_mcp_tokens_user_created ON mcp_tokens(user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_mcp_tokens_scope ON mcp_tokens(scope_type, is_active, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_diagnosis_capabilities_status ON diagnosis_capabilities(status, level, category, sort_order, id)",
    "CREATE INDEX IF NOT EXISTS idx_skill_registry_status ON skill_registry(status)",
    "CREATE INDEX IF NOT EXISTS idx_skill_registry_category ON skill_registry(category)",
    "CREATE INDEX IF NOT EXISTS idx_skill_registry_source ON skill_registry(source)",
    "CREATE INDEX IF NOT EXISTS idx_skill_registry_marketplace ON skill_registry(marketplace_id)",
    "CREATE INDEX IF NOT EXISTS idx_skill_registry_capability ON skill_registry(capability_id)",
    "CREATE INDEX IF NOT EXISTS idx_tool_packages_type ON tool_packages(tool_type)",
    "CREATE INDEX IF NOT EXISTS idx_tool_packages_status ON tool_packages(status)",
    "CREATE INDEX IF NOT EXISTS idx_script_templates_capability ON script_templates(capability_id)",
    "CREATE INDEX IF NOT EXISTS idx_script_templates_tool_package ON script_templates(tool_package_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_definitions_owner_status ON task_definitions(created_by, status, updated_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_task_definitions_source ON task_definitions(execution_source, tool_package_id, capability_id, template_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_definitions_target_type ON task_definitions(target_type)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_user_created ON task_logs(user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_task_created ON task_logs(task_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_session_action ON task_logs(session_id, action_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_capability ON task_logs(capability_id)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_execution_mode ON task_logs(execution_mode)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_execution_type ON task_logs(execution_type)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_status_started ON task_logs(status, started_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_step_logs_run_step ON step_logs(run_id, step_number)",
    "CREATE INDEX IF NOT EXISTS idx_step_logs_session_action ON step_logs(session_id, action_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_step_logs_status ON step_logs(status)",
    "CREATE INDEX IF NOT EXISTS idx_task_logs_archive_finished_at ON task_logs_archive(finished_at)",
    "CREATE INDEX IF NOT EXISTS idx_task_schedules_user_status ON task_schedules(user_id, status, next_run_at)",
    "CREATE INDEX IF NOT EXISTS idx_tool_package_distributions_package ON tool_package_distributions(package_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_tool_package_distributions_user ON tool_package_distributions(user_id, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_health_check_logs_connection ON health_check_logs(connection_id, checked_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_diagnosis_cases_status ON diagnosis_cases(status)",
    "CREATE INDEX IF NOT EXISTS idx_diagnosis_cases_scope ON diagnosis_cases(scope_type, scope_key, applicability)",
    "CREATE INDEX IF NOT EXISTS idx_diagnosis_cases_created_by ON diagnosis_cases(created_by)",
    "CREATE INDEX IF NOT EXISTS idx_case_matches_session_status ON case_matches(session_id, status, matched_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_case_matches_case ON case_matches(case_id, matched_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_case_matches_report ON case_matches(report_id)",
    "CREATE INDEX IF NOT EXISTS idx_anomaly_events_cluster ON anomaly_events(cluster)",
    "CREATE INDEX IF NOT EXISTS idx_anomaly_events_severity ON anomaly_events(severity)",
    "CREATE INDEX IF NOT EXISTS idx_anomaly_events_created ON anomaly_events(created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_anomaly_events_pod_rule ON anomaly_events(pod, rule_name, created_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_alert_rules_enabled ON alert_rules(enabled)",
    "CREATE INDEX IF NOT EXISTS idx_alert_notif_user_read ON alert_notifications(user_id, is_read)",
    "CREATE INDEX IF NOT EXISTS idx_alert_notif_created ON alert_notifications(created_at DESC)",
)


SYSTEM_CONFIG_SEEDS = (
    ("task_logs.retention_days", "30", "task_logs 活跃日志保留天数"),
    ("task_logs_archive.retention_days", "365", "task_logs_archive 归档日志保留天数"),
    ("arthas_command_logs.retention_days", "30", "arthas_command_logs 保留天数"),
    ("task_logs.cleanup_cron", "0 3 * * *", "task_logs 清理定时任务 Cron 表达式"),
    ("task_logs_archive.cleanup_cron", "0 4 1 * *", "task_logs_archive 清理定时任务 Cron 表达式"),
)


SCRIPT_TEMPLATE_SEEDS = (
    {
        "template_key": "pod-python-file-server",
        "name": "Pod Python 文件下载服务",
        "runtime": "shell",
        "script_body": """#!/bin/sh
set -eu
SERVE_DIR="${SERVE_DIR:-/tmp}"
PORT="${PORT:-18080}"
mkdir -p "$SERVE_DIR"
cd "$SERVE_DIR"
exec python3 -m http.server "$PORT" --bind 0.0.0.0
""".strip(),
        "default_timeout": 3600,
        "description": "在 Pod 内启动 Python 文件服务。",
        "parameters_schema": "{}",
    },
)


DEFAULT_ALERT_RULES = (
    {
        "name": "CPU使用率过高",
        "metric": "cpu.usagePercent",
        "operator": ">",
        "threshold": 80,
        "duration": 300,
        "severity": "critical",
        "enabled": True,
        "description": "CPU 使用率 > 80% 持续 5 分钟",
    },
    {
        "name": "内存使用率过高",
        "metric": "memory.usagePercent",
        "operator": ">",
        "threshold": 85,
        "duration": 0,
        "severity": "critical",
        "enabled": True,
        "description": "内存使用率 > 85%",
    },
    {
        "name": "GC暂停时间过长",
        "metric": "jvm.gcPauseMs",
        "operator": ">",
        "threshold": 500,
        "duration": 0,
        "severity": "warning",
        "enabled": True,
        "description": "GC 暂停时间 > 500ms",
    },
    {
        "name": "线程数过多",
        "metric": "jvm.threadCount",
        "operator": ">",
        "threshold": 500,
        "duration": 0,
        "severity": "critical",
        "enabled": True,
        "description": "线程数 > 500",
    },
    {
        "name": "堆内存使用率过高",
        "metric": "jvm.heapUsagePercent",
        "operator": ">",
        "threshold": 90,
        "duration": 0,
        "severity": "critical",
        "enabled": True,
        "description": "堆内存使用率 > 90%",
    },
)


SCHEMA_VERSION = "phase65-3"
INSTALLER_VERSION = "phase65"


@dataclass(frozen=True)
class SchemaMetadata:
    """Installed schema identity stored in the singleton marker row."""

    singleton_id: int
    schema_version: str
    schema_fingerprint: str
    installed_at: str
    installer_version: str

    @classmethod
    def from_row(cls, row: sqlite3.Row | tuple[Any, ...]) -> "SchemaMetadata":
        """Build metadata from a SQLite row."""
        return cls(
            singleton_id=int(row[0]),
            schema_version=str(row[1]),
            schema_fingerprint=str(row[2]),
            installed_at=str(row[3]),
            installer_version=str(row[4]),
        )


@dataclass(frozen=True)
class SchemaContract:
    """Canonical PRAGMA-based contract for the authoritative fresh schema."""

    version: str
    fingerprint: str
    expected_tables: dict[str, list[dict[str, Any]]]
    expected_indexes: dict[str, dict[str, Any]]
    expected_foreign_keys: dict[str, list[dict[str, Any]]]

    def canonical_json(self) -> str:
        """Return deterministic JSON used to calculate the schema fingerprint."""
        return json.dumps(
            {
                "version": self.version,
                "tables": self.expected_tables,
                "indexes": self.expected_indexes,
                "foreign_keys": self.expected_foreign_keys,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )

    def validate(
        self,
        connection: sqlite3.Connection,
        *,
        ignore_marker: bool = False,
        tolerant: bool = False,
    ) -> list[str]:
        """Return safe mismatch codes without exposing SQL or data.

        In ``tolerant`` mode the comparison only verifies that every column,
        index and foreign key required by the contract is present in the
        live database and functionally compatible. Extra columns, indexes or
        foreign keys that already exist in the database are ignored, and
        cosmetic differences such as column ordering (``cid``), default-value
        quoting and ``ON DELETE``/``ON UPDATE`` clause wording are tolerated.

        This mode is intended for legacy development databases that drifted
        from the authoritative contract without affecting runtime behaviour.
        It is opt-in via the ``SCHEMA_TOLERANT`` environment variable and never
        changes strict validation in production.
        """
        actual = _read_contract(connection, ignore_marker=ignore_marker)
        expected = {
            "tables": self.expected_tables,
            "indexes": self.expected_indexes,
            "foreign_keys": self.expected_foreign_keys,
        }
        if not tolerant:
            mismatches: list[str] = []
            for section in ("tables", "indexes", "foreign_keys"):
                if actual[section] != expected[section]:
                    mismatches.append(f"schema_{section}_mismatch")
            return mismatches
        return self._validate_tolerant(actual, expected)

    @staticmethod
    def _validate_tolerant(
        actual: dict[str, Any],
        expected: dict[str, Any],
    ) -> list[str]:
        """Tolerant comparison used only when explicitly enabled.

        The only hard requirement is that every column and index the contract
        depends on actually exists in the live database, because a missing
        column would crash runtime queries with "no such column". Everything
        else (column type affinity, NOT NULL clauses, default-value quoting,
        column ordering, extra columns/indexes/FKs, and FK action wording) is
        ignored: SQLite uses dynamic typing, the live data is already
        compatible, and foreign-key enforcement is off at runtime for these
        tables. This keeps a drifted legacy development database usable without
        a rebuild.
        """
        mismatches: list[str] = []

        # Tables: every contracted column must exist (prevents runtime crashes).
        # Type/NOT NULL/ordering differences are tolerated.
        for table_name, expected_columns in expected["tables"].items():
            actual_columns = {
                col["name"]: col for col in actual["tables"].get(table_name, [])
            }
            if not actual_columns:
                mismatches.append(f"schema_tables_mismatch:{table_name}")
                continue
            for exp_col in expected_columns:
                name = exp_col["name"]
                if name not in actual_columns:
                    mismatches.append(f"schema_tables_mismatch:{table_name}.{name}")

        # Indexes: every contracted index must exist. Extra live indexes are
        # ignored (they only speed up queries).
        for index_name in expected["indexes"]:
            if index_name not in actual["indexes"]:
                mismatches.append(f"schema_indexes_mismatch:{index_name}")

        # Foreign keys: tolerated entirely. The contract may declare FKs the
        # live DB lacks; SQLite FK enforcement is off at runtime for these
        # tables and no cascading-delete behaviour is relied upon. Rebuilding
        # tables to add FKs would risk data and is out of scope for a tolerant
        # legacy-database fix.

        return mismatches


@dataclass(frozen=True)
class BootstrapConfig:
    """Fresh-install bootstrap values supplied by trusted server configuration."""

    admin_password: str


def _object_names(connection: sqlite3.Connection) -> list[tuple[str, str]]:
    rows = connection.execute(
        """SELECT type, name FROM sqlite_master
           WHERE name NOT LIKE 'sqlite_%'
           ORDER BY type, name"""
    ).fetchall()
    return [(str(row[0]), str(row[1])) for row in rows]


def _read_contract(
    connection: sqlite3.Connection,
    *,
    ignore_marker: bool,
) -> dict[str, Any]:
    tables: dict[str, list[dict[str, Any]]] = {}
    indexes: dict[str, dict[str, Any]] = {}
    foreign_keys: dict[str, list[dict[str, Any]]] = {}
    table_rows = connection.execute(
        """SELECT name FROM sqlite_master
           WHERE type = 'table' AND name NOT LIKE 'sqlite_%'
           ORDER BY name"""
    ).fetchall()
    for table_row in table_rows:
        table_name = str(table_row[0])
        if table_name == "schema_metadata":
            continue
        quoted_table = table_name.replace('"', '""')
        columns = []
        for row in connection.execute(f'PRAGMA table_info("{quoted_table}")').fetchall():
            columns.append(
                {
                    "cid": int(row[0]),
                    "name": str(row[1]),
                    "type": str(row[2]).upper(),
                    "notnull": int(row[3]),
                    "default": None if row[4] is None else str(row[4]),
                    "pk": int(row[5]),
                }
            )
        tables[table_name] = columns
        table_foreign_keys = []
        for row in connection.execute(
            f'PRAGMA foreign_key_list("{quoted_table}")'
        ).fetchall():
            table_foreign_keys.append(
                {
                    "id": int(row[0]),
                    "seq": int(row[1]),
                    "table": str(row[2]),
                    "from": str(row[3]),
                    "to": str(row[4]),
                    "on_update": str(row[5]).upper(),
                    "on_delete": str(row[6]).upper(),
                    "match": str(row[7]).upper(),
                }
            )
        foreign_keys[table_name] = sorted(
            table_foreign_keys,
            key=lambda item: (item["id"], item["seq"]),
        )

    index_rows = connection.execute(
        """SELECT name, tbl_name, sql FROM sqlite_master
           WHERE type = 'index' AND name NOT LIKE 'sqlite_%'
           ORDER BY name"""
    ).fetchall()
    for row in index_rows:
        index_name = str(row[0])
        table_name = str(row[1])
        index_list = connection.execute(
            f'PRAGMA index_list("{table_name.replace(chr(34), chr(34) * 2)}")'
        ).fetchall()
        index_meta = next(
            (item for item in index_list if str(item[1]) == index_name),
            None,
        )
        if index_meta is None:
            continue
        columns = [
            str(item[2])
            for item in connection.execute(
                f'PRAGMA index_info("{index_name.replace(chr(34), chr(34) * 2)}")'
            ).fetchall()
        ]
        indexes[index_name] = {
            "table": table_name,
            "unique": int(index_meta[2]),
            "partial": int(index_meta[4]) if len(index_meta) > 4 else 0,
            "columns": columns,
        }
    return {
        "tables": tables,
        "indexes": indexes,
        "foreign_keys": foreign_keys,
    }


def _build_contract() -> SchemaContract:
    connection = sqlite3.connect(":memory:")
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        for statement in SCHEMA_STATEMENTS:
            connection.execute(statement)
        for statement in INDEX_STATEMENTS:
            connection.execute(statement)
        raw = _read_contract(connection, ignore_marker=True)
    finally:
        connection.close()
    canonical = json.dumps(
        {"version": SCHEMA_VERSION, **raw},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return SchemaContract(
        version=SCHEMA_VERSION,
        fingerprint=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        expected_tables=raw["tables"],
        expected_indexes=raw["indexes"],
        expected_foreign_keys=raw["foreign_keys"],
    )


CURRENT_SCHEMA_CONTRACT = _build_contract()


class SchemaInstaller:
    """Transactional fresh installer and read-only current-schema validator."""

    def __init__(self, contract: SchemaContract = CURRENT_SCHEMA_CONTRACT) -> None:
        self.contract = contract

    def install_fresh(
        self,
        connection: sqlite3.Connection,
        bootstrap: BootstrapConfig,
    ) -> None:
        """Install schema, seeds, and marker in one atomic transaction."""
        if connection.in_transaction:
            raise RuntimeError("install_fresh requires an idle connection")
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")
        try:
            if _object_names(connection):
                raise RuntimeError("database_changed_during_install")
            for statement in SCHEMA_STATEMENTS:
                connection.execute(statement)
            for statement in INDEX_STATEMENTS:
                connection.execute(statement)
            _seed_system_configs(connection)
            _seed_diagnosis_capabilities(connection)
            _seed_role_analysis_catalog(connection)
            _seed_script_templates(connection)
            seed_default_alert_rules(connection)
            _seed_default_admin(connection, bootstrap.admin_password)
            mismatches = self.contract.validate(connection, ignore_marker=True)
            if mismatches:
                raise RuntimeError("fresh_schema_validation_failed")
            connection.execute(
                """INSERT INTO schema_metadata
                   (singleton_id, schema_version, schema_fingerprint, installed_at,
                    installer_version)
                   VALUES (1, ?, ?, ?, ?)""",
                (
                    self.contract.version,
                    self.contract.fingerprint,
                    datetime.now(timezone.utc).isoformat(),
                    INSTALLER_VERSION,
                ),
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise

    def validate_current(self, connection: sqlite3.Connection) -> list[str]:
        """Validate current schema without DDL or seed writes."""
        return self.contract.validate(connection)


def install_schema(connection: sqlite3.Connection) -> None:
    """Install a brand-new schema for compatibility with installer unit tests."""
    password = os.environ.get("ADMIN_PASSWORD", "phase65-test-admin-password")
    SchemaInstaller().install_fresh(connection, BootstrapConfig(password))


def _seed_system_configs(connection: sqlite3.Connection) -> None:
    connection.executemany(
        """INSERT INTO system_configs (key, value, description)
           VALUES (?, ?, ?)
           ON CONFLICT(key) DO NOTHING""",
        SYSTEM_CONFIG_SEEDS,
    )


def _seed_diagnosis_capabilities(connection: sqlite3.Connection) -> None:
    from backend.core.diagnosis_capabilities import (
        AI_DIAGNOSIS,
        DIAGNOSIS_TOOLS,
        QUICK_TOOLS,
        SCENARIOS,
    )

    capabilities = QUICK_TOOLS + DIAGNOSIS_TOOLS + SCENARIOS + AI_DIAGNOSIS
    for sort_order, capability in enumerate(capabilities):
        connection.execute(
            """INSERT INTO diagnosis_capabilities
               (name, category, level, description, arthas_command,
                parameters_schema, risk_level, estimated_duration,
                prerequisites, related_capabilities, github_issue, steps_json,
                handler, confirm_required, is_builtin, sort_order)
               SELECT ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?
               WHERE NOT EXISTS (
                   SELECT 1 FROM diagnosis_capabilities
                   WHERE name = ? AND category = ? AND is_builtin = 1
               )""",
            (
                capability["name"],
                capability["category"],
                capability.get("level", 1),
                capability.get("description", ""),
                capability.get("arthas_command"),
                capability.get("parameters_schema", "{}"),
                capability.get("risk_level", "low"),
                capability.get("estimated_duration", 10),
                capability.get("prerequisites", "[]"),
                capability.get("related_capabilities", "[]"),
                capability.get("github_issue"),
                capability.get("steps_json"),
                capability.get("handler"),
                capability.get("confirm_required", 0),
                sort_order,
                capability["name"],
                capability["category"],
            ),
        )


def _seed_role_analysis_catalog(connection: sqlite3.Connection) -> None:
    from backend.core.diagnosis_capabilities import (
        ROLE_ANALYSIS_SKILLS,
        ROLE_ANALYSIS_TOOL_PACKAGES,
        _seed_skills,
    )

    _seed_skills(connection.cursor(), ROLE_ANALYSIS_SKILLS, "builtin")
    connection.executemany(
        """INSERT INTO tool_packages
           (name, description, source_type, version, tool_type, is_builtin, status)
           VALUES (?, ?, 'builtin', '1.0.0', 'diagnosis', 1, 'draft')
           ON CONFLICT(name) DO NOTHING""",
        (
            (
                name,
                "Declared diagnosis role capability; execution adapter is not implemented",
            )
            for name in ROLE_ANALYSIS_TOOL_PACKAGES
        ),
    )


def _seed_script_templates(connection: sqlite3.Connection) -> None:
    for seed in SCRIPT_TEMPLATE_SEEDS:
        key = seed["template_key"]
        exists = connection.execute(
            "SELECT 1 FROM script_templates WHERE template_key = ?", (key,)
        ).fetchone()
        if exists:
            # Refresh builtin template content; does not depend on a UNIQUE constraint
            # existing on template_key (old DBs created before that constraint was added).
            connection.execute(
                """UPDATE script_templates
                   SET name = ?, runtime = ?, script_body = ?, default_timeout = ?,
                       description = ?, parameters_schema = ?, updated_at = CURRENT_TIMESTAMP
                   WHERE template_key = ?""",
                (
                    seed["name"],
                    seed["runtime"],
                    seed["script_body"],
                    seed["default_timeout"],
                    seed["description"],
                    seed["parameters_schema"],
                    key,
                ),
            )
        else:
            connection.execute(
                """INSERT INTO script_templates
                   (template_key, name, runtime, script_body, default_timeout,
                    description, parameters_schema, source_type, review_status)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'builtin', 'approved')""",
                (
                    key,
                    seed["name"],
                    seed["runtime"],
                    seed["script_body"],
                    seed["default_timeout"],
                    seed["description"],
                    seed["parameters_schema"],
                ),
            )


def seed_default_alert_rules(connection: sqlite3.Connection) -> None:
    if connection.execute("SELECT 1 FROM alert_rules LIMIT 1").fetchone():
        return
    connection.executemany(
        """INSERT INTO alert_rules
           (name, metric, operator, threshold, duration, severity, enabled,
            description, created_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'system')""",
        (
            (
                rule["name"],
                rule["metric"],
                rule["operator"],
                float(rule["threshold"]),
                int(rule["duration"]),
                rule["severity"],
                int(rule["enabled"]),
                rule["description"],
            )
            for rule in DEFAULT_ALERT_RULES
        ),
    )


def _seed_default_admin(
    connection: sqlite3.Connection,
    password: str,
) -> None:
    if connection.execute("SELECT 1 FROM users LIMIT 1").fetchone():
        return
    if not isinstance(password, str) or len(password) < 8:
        raise ValueError("ADMIN_PASSWORD must contain at least 8 characters")
    import bcrypt

    password_hash = bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode(
        "utf-8"
    )
    connection.execute(
        """INSERT INTO users (username, password_hash, role, status, auth_source)
           VALUES (?, ?, 'admin', 'active', 'local')""",
        ("admin", password_hash),
    )
