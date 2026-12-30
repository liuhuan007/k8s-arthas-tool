# [Phase 6.5](../specs/release-baseline.md) 发布运行手册

## 1. 支持边界

[Phase 6.5](../specs/release-baseline.md) 的正式发布基线为 Python 3.11+、Flask、SQLite、单实例。默认角色运行时为 `builtin`；`agentscope` 仅是同进程、显式选择的单诊断角色分析运行时，版本必须精确为 `agentscope==2.0.4.post1`。

本版本只支持空库重建，不支持旧库迁移、原位升级、启动期 `ALTER TABLE`、reconcile 或 backfill。部署只支持一个应用进程/Pod，不支持 HA、多副本、共享 SQLite、HPA、多 worker、AgentScope Team 或隔离 Worker。

所有真实动作保持唯一治理链：

```text
CapabilityRegistry
  -> SafetyGate
  -> ActionExecutor
  -> Task Center
  -> task_logs.id（API 对外 run_id）
  -> Evidence
```

## 2. 发布前必需配置

必须从受控 Secret 注入以下环境变量，不得写入镜像、Kubernetes 清单、日志或 evidence bundle：

- `SECRET_KEY`：至少 16 个字符，重启后保持稳定。
- `ADMIN_PASSWORD`：至少 8 个字符，仅用于 fresh database bootstrap。
- `DB_FILE`：默认 `/app/data/db/arthas.db`。
- `OUTPUT_DIR`：默认 `/app/data/profiler`。
- `CONFIG_DIR`：默认 `/app/data/config`。
- `AGENT_ROLE_RUNTIME`：`builtin` 或 `agentscope`，默认 `builtin`。

Kubernetes 权威清单位于 [`deploy/k8s/single-instance.yaml`](../../deploy/k8s/single-instance.yaml)。部署前必须预先创建 `k8s-arthas-secrets`，其键为 `SECRET_KEY` 和 `ADMIN_PASSWORD`。仓库不提交 Secret 对象或占位 secret 值。

## 3. G0–G6 发布门禁

### G0：静态基线

```bash
python tools/check_python_runtime.py
python tools/check_docs_integrity.py --root docs --fail-on-broken-links --fail-on-active-duplicates
pytest tests/test_docs_architecture_contract.py tests/test_release_manifest_contract.py -q
git diff --check
```

### G1：数据库与启动

```bash
pytest tests/test_database_authority_schema.py \
       tests/test_database_reset_tool.py \
       tests/test_server_startup.py \
       tests/test_release_preflight.py -q
```

### G2：builtin / AgentScope 双 lane

builtin 环境只安装 `requirements.txt + requirements-test.txt`，且必须满足：

```bash
python -c "import importlib.util; assert importlib.util.find_spec('agentscope') is None"
make test-builtin
```

AgentScope lane 必须安装精确 pin，并使用已认证 wheel/runtime；专属测试不得 skip：

```bash
CI_REQUIRE_AGENTSCOPE_RUNTIME=1 make test-agentscope
```

### G3：双 Docker smoke

```bash
make docker-smoke-builtin
make docker-smoke-agentscope
```

两条 lane 均必须完成 build、Python/runtime 检查、fresh preflight、容器启动和 `/api/health` READY 轮询。

### G4：治理链与安全

```bash
pytest tests/test_agent_cpu_auto_execution.py \
       tests/test_cpu_profiler_confirmation.py \
       tests/test_cpu_task34_vertical_integration.py \
       tests/test_cpu_evidence_report_memory.py \
       tests/test_cpu_high_diagnosis_closed_loop.py -q
```

进程内 integration test 只证明治理链和持久化契约，不构成真实 G5 证据。

### G5：真实 CPU E2E

按 [`cpu-e2e-runbook.md`](cpu-e2e-runbook.md) 在 protected release environment 中运行：

```bash
make e2e-cpu-real
```

只有真实环境返回 `PASS` 且退出码为 `0` 才能放行。`FAIL/1` 和 `BLOCKED/2` 都阻断发布；fake transport 测试不得代替 G5。

### G6：最终一致性

```bash
make release-gate
git status --short
git diff --check
```

确认工作区没有运行产生的数据库、secret、日志或私有 Profiler artifact。

## 4. Fresh install 与重启

1. 确认 `DB_FILE` 不存在、为零字节，或为没有用户对象的空 SQLite 文件。
2. 显式设置稳定的 `SECRET_KEY` 和 `ADMIN_PASSWORD`。
3. 运行：

```bash
python tools/release_preflight.py --json
```

fresh install 在单个 `BEGIN IMMEDIATE` 事务内创建表、索引和 seed，校验 canonical PRAGMA contract 后最后写入 `schema_metadata`。失败必须完整回滚。

正常重启时，当前库必须同时满足：

- `schema_metadata.schema_version == 1`；
- marker fingerprint 等于当前 canonical fingerprint；
- 实际 PRAGMA contract 完全一致。

当前库只读验证，不执行 DDL 或 seed。

## 5. 旧库拒绝与受控重建

旧库、部分库、marker 缺失/错误、fingerprint mismatch、PRAGMA mismatch 或 corrupt DB 必须 fail closed，后台服务不得启动，`/api/health` 返回 503。

恢复流程：

1. 停止服务并确认没有进程持有数据库。
2. 备份数据库及关联 sidecar；如存在活跃 `-wal` 或 `-shm`，先调查并停止写入者。
3. 先执行 dry-run：

```bash
python tools/reset_database.py --dry-run
```

4. 审核输出后，显式设置 `ADMIN_PASSWORD`，再执行工具要求的确认式 reset。
5. 工具必须先备份，再删除/移走旧库，并初始化 fresh DB；初始化失败时恢复备份。
6. 重新运行 preflight，确认状态为 `CURRENT` 后才启动服务。

不得手工对旧库执行 `ALTER TABLE`、复制新 marker、reconcile 或 backfill。

## 6. Kubernetes 发布与回滚

发布：

1. 创建外部 Secret。
2. 校验清单固定 `replicas: 1`、`strategy.type: Recreate`、一个应用容器、无 HPA/多 worker。
3. 将初始化容器和应用容器固定到同一镜像摘要。镜像使用 UID 和 GID 10001，Pod 设置 `fsGroup: 10001` 和 `OnRootMismatch`。挂载已有卷前先备份并确认存储驱动的属组处理方式，检查该身份对卷根目录、配置、数据库及采样目录有写权限。卷根属组合规时，子目录权限仍可能不正确。
4. 应用 PVC、Service、Deployment 清单。初始化容器只在对应条目缺失时复制默认 `config/agents` 目录和 `config/external_links.json`。已有角色目录按整体保留，缺少新角色时需先比对配置。集群凭据和 LDAP 私有配置由部署方独立提供。
5. 等待 readiness `/api/health` 返回 `200`、`status=ready`。
6. 执行 G5，并归档 evidence bundle。

回滚：

- 同步回滚初始化容器和应用镜像，保持单实例 `Recreate`，核对已持久化的角色配置与卷权限。镜像回滚不会恢复已有配置。
- 数据库不可向旧 schema 原位降级；必须停止服务、保留原库备份，并使用与回滚版本匹配的已验证空库重新初始化。
- 发布失败期间不得运行第二副本规避单实例约束。

## 7. 存活与就绪判定

Kubernetes 存活探针使用 `GET /api/live`，仅确认 HTTP 进程可响应。数据库忙或采样目录不可写时，检查就绪详情和在途任务，避免重启打断采样。

`GET /api/health`：

- `READY`：HTTP 200，包含 `ok=true`、`status=ready`、runtime 和 database state。
- 未启动、初始化中、启动失败或运行降级时返回 HTTP 503。通过 `GET /api/health?details=1` 查看问题及最近正常时间。

health payload 不得包含数据库路径、SQL、provider 原始异常、token、connection id 或 secret。
