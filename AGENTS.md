# AGENTS.md

This file provides guidance to Codex (Codex.ai/code) when working with code in this repository.

## Project Overview

K8s Arthas Tool is a Java performance diagnosis platform for Kubernetes Pods. It combines Alibaba Arthas and async-profiler with kubectl to enable zero-intrusion diagnostics without code changes or service restarts.

**Agent entry point**: `llms.txt` at the repository root (also served at `GET /llms.txt` by the running app) is the curated index for AI agents — access paths (MCP stdio / MCP-over-HTTP / REST), the governed action chain, the diagnosis capability surface, current agent autonomy limits, and the authoritative doc map. Read it before exploring the codebase.

## Common Commands

### Development

```bash
# Install dependencies
pip install -r requirements.txt

# Run locally (default 127.0.0.1:5005)
python server.py

# Run with custom port/host
python server.py --port 8080
python server.py --host 0.0.0.0
```

### Deployment

```bash
# Quick start (auto-deps + open browser)
./deploy.sh

# Background mode
./deploy.sh --daemon

# Daemon with external access (jump server)
./deploy.sh --daemon --host 0.0.0.0

# Install as systemd service
./deploy.sh --systemd

# Stop service
./deploy.sh --stop

# Check status
./deploy.sh --status

# Install Arthas JAR to Pod
./deploy.sh --install-arthas <namespace> <pod-name>
```

### Docker

```bash
# Build image
docker build -f deploy/Dockerfile -t arthas-k8s-tool:latest .

# Run with kubeconfig mounted
docker run -d \
  --name arthas-tool \
  -p 5005:5005 \
  -v ~/.kube:/root/.kube:ro \
  -v $(pwd)/data/profiler:/app/data/profiler \
  arthas-k8s-tool:latest
```

## Architecture

### Backend Layout

1. **server.py** (~2600 lines) - Flask app: page routes plus the endpoints that are NOT in `api/` blueprints, including `/api/gc/*` (GC log probe / download / analyze) and `/api/pod/*`
2. **api/** - one blueprint per domain: auth, clusters, users, audit, diagnosis, tasks (task_center + task_batch), toolbox, skills, hotfix, knowledge, cli, agent, model gateway, MCP (standard + proxy)
3. **backend/core/** - the execution core: `kubectl.py`, `arthas_agent.py`, `arthas_client.py`, `connection.py`, `profiler.py`; `backend/profiler_backend.py` is a compat shim re-exporting it
4. **backend/pod_monitor.py** (~860 lines) - Pod metrics: cgroup CPU/memory, ps process list, /proc/net, Pod status
5. **services/** - governance and platform services: agent_harness (SafetyGate / ActionExecutor / Evidence / report), batch orchestration, skill registry, model gateway, MCP server, audit, LDAP
6. **services/evidence_parsers/** - artifact understanding: collapsed stacks, GC logs (JDK 8 legacy + JDK 9+ unified), thread dumps, HPROF heap dumps

For the agent-facing access contract, the governed action chain and current capability boundaries, read `llms.txt` (also served at `GET /llms.txt`). For module boundaries and stage scope, read `docs/MVP_ARCHITECTURE.md` and `docs/specs/01-system-overview.md`.

### Frontend Structure

- `static/index.html` - Main entry
- `static/js/app-ui.js` (~8000 lines) - Main UI: clusters/diagnosis/monitoring/analysis
- `static/js/app-terminal.js` (~620 lines) - Terminal: kubectl exec/Tab completion/history
- `static/js/components/` - per-page components (toolbox, diagnose, task-center, batch dashboard, ...)
- `static/css/app.css` - Dark theme styles

### Database (SQLite: `data/db/arthas.db`)

Empty-database rebuild only; a drifted or non-empty incompatible database fails closed (`admin_password_required`, `schema_contract_mismatch`). Tables include users, user_clusters, audit_logs, clusters, connections, task_logs (+ archive), profiler_tasks, diagnosis_capabilities, skill_registry, model_configs, agent_sessions / agent_events, schema_metadata.

See `docs/references/database-schema.md` for the full schema.

## Key Concepts

### ArthasConnection Short-Circuit Reuse

```
① HTTP reachable → reuse directly, no port-forward rebuild
② Agent already running → only establish port-forward
③ Fresh connection → agent + port-forward + HTTP ping
```

### Profiler Output Naming

Format: `{type}-{identifier}-{podName}-{YYYYMMDDHHmmss}.{ext}`

Examples:
- `profiler-cpu-udc-7cc5-20260322153847.html`
- `heap-udc-7cc5-20260322153847.hprof`
- `threaddump-udc-7cc5-20260322153847.txt`

All outputs saved to `data/profiler/`.

### Arthas JAR Detection Priority

```
/app/arthas/arthas-boot.jar     ← Recommended
/opt/arthas/arthas-boot.jar
/arthas/arthas-boot.jar
/home/admin/arthas-boot.jar
```

## Dependencies

- Python 3.11+
- kubectl 1.20+
- Target Pod: Java 8+ with exec permissions
- Arthas JAR 3.7+

Python packages: `flask>=3.0.0`, `flask-cors>=4.0.0`

## File Locations

- `clusters.json` - Cluster configuration (auto-generated)
- `arthas.db` - SQLite database
- `data/profiler/` - Sampling outputs (auto-created)
- `deploy/rbac.yaml` - Minimal kubectl RBAC permissions

## Testing Arthas Connection

```bash
# Check Arthas startup log
kubectl exec -n <ns> <pod> -- tail -30 /tmp/arthas_start.log

# Verify JAR exists
kubectl exec -n <ns> <pod> -- ls -la /app/arthas/

# Check Java version
kubectl exec -n <ns> <pod> -- java -version

# Check port availability
kubectl exec -n <ns> <pod> -- ss -tlnp | grep 8563
```

## kubectl RBAC Requirements

See `deploy/rbac.yaml` for minimal permissions:
- `pods` (get, list)
- `pods/exec` (create)
- `pods/portforward` (create)
- `pods/log` (get)
- `namespaces` (list)

## Multi-User Authentication

- **Bootstrap admin**: username `admin`; the password comes from the `ADMIN_PASSWORD` environment variable (minimum 8 characters). There is **no built-in default password** — a fresh install without `ADMIN_PASSWORD` fails closed with `admin_password_required` rather than seeding a known credential.
- **Database tables**: `users`, `user_clusters`, `audit_logs` (multi-account system)
- **User roles**: `admin` / `user` — admin sees all data, regular users see only their assigned clusters
- **Data isolation**: All queries filter by `user_id` except admin
- **Login flow**: `login.html` → authenticate → redirect to `index.html`
- **Admin pages**: `static/user-management.html` (user CRUD), `static/audit-logs.html` (audit logs)
- **Frontend**: Include `{credentials: 'include'}` in fetch calls to send session cookie

## Skill 调度规则 (using-superpowers)

收到任何消息后，在回复/行动前必须：
1. 检查是否有 skill 适用（哪怕 1% 可能也要调用）
2. 调用 skill 后再行动，不跳过

优先级：
- Process skills（brainstorming, debugging）先于 Implementation skills
- 用户指令 > skill 指令 > 系统默认

前端页面功能触发规则：
- 涉及前端页面/组件/UI功能时，必须调用 `ui-ux-pro-max` skill
- 涉及前端设计/样式/交互时，必须调用 `frontend-design` skill
- 必要时给出可运行的 demo HTML 交互页面，供用户预览确认后再正式实现。demo 需遵循项目规范：原生 JavaScript（不用框架）、暗色主题、CSS 变量、与现有 static/ 结构一致。统一入口：`http://127.0.0.1:5005/demo.html`，demo 文件存放于 `static/demo/`

## 方向性架构决策门禁

涉及框架大版本、Python 最低版本、同进程/隔离部署、数据库权威、兼容与迁移策略时，Codex 必须先询问用户并获得确认，再写入设计或实施。
