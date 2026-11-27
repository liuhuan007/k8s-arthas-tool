# Phase 6.5 真实 CPU E2E 运行手册

## 1. 目的与证据等级

本手册用于执行 Phase 6.5 的真实 G5：外部 Kubernetes 上运行可预测 Java CPU 热点，通过已部署平台的公共 HTTP API 完成 session、analyze、固定五步 plan、四个低风险 run、Profiler 确认、Evidence、报告和 collapsed 产物验证。

`tests/test_cpu_release_e2e_contract.py` 使用 fake transport，只验证 harness 状态机、退出码、脱敏和 manifest 校验，不能作为 G5 PASS 证据。进程内 Task Center integration 也不能冒充外部 Kubernetes/Arthas 验收。

## 2. 退出码

- `PASS`：退出码 `0`；所有真实前置和不变量均通过。
- `FAIL`：退出码 `1`；外部环境可访问，但产品行为或证据违反契约。
- `BLOCKED`：退出码 `2`；缺少 Kubernetes、唯一 Ready Java Pod、Java 进程、平台 readiness、凭据、Arthas/Task Center runner、Profiler 能力或 artifact 下载条件。

Protected release workflow 对 `1` 和 `2` 都必须失败。只有 manifest 中 `status=PASS` 才能发布。

## 3. 必需环境变量

从 protected environment 注入：

- `E2E_BASE_URL`
- `E2E_USERNAME`
- `E2E_PASSWORD`
- `E2E_KUBE_CONTEXT`：仅用于 `kubectl --context` 选择集群访问上下文
- `E2E_CLUSTER_NAME`：平台内部稳定 service scope 的集群名，不能用 kube context 代替
- `E2E_NAMESPACE`
- `E2E_SERVICE_NAME`
- `E2E_CONTAINER_NAME`
- `CPU_E2E_WORKLOAD_IMAGE`
- `E2E_EXPECTED_HOT_METHOD_REGEX`，默认 `com\.example\.phase65\.HotCpuApplication\.spinCpu`
- `E2E_EVIDENCE_DIR`
- `E2E_RUNTIME`，正式发布验收先使用 `builtin`
- 可选 `E2E_TIMEOUT_SECONDS`

不得把密码、token、kubeconfig 或私有 registry credential 写入 `e2e/release/cpu-high.env.example` 或 evidence bundle。

## 4. 构建与部署热点 workload

源码和清单：

- `e2e/release/cpu-hotspot/HotCpuApplication.java`
- `e2e/release/cpu-hotspot/Dockerfile`
- `e2e/release/cpu-hotspot/deployment.yaml`

构建并推送：

```bash
# 构建上下文必须是仓库根：镜像要 COPY 仓库内 vendored 的 tools/arthas/arthas-boot.jar
docker build -t "$CPU_E2E_WORKLOAD_IMAGE" -f e2e/release/cpu-hotspot/Dockerfile .
docker push "$CPU_E2E_WORKLOAD_IMAGE"
```

渲染镜像变量并部署到目标 namespace。示例：

```bash
python -c "import os,pathlib; p=pathlib.Path('e2e/release/cpu-hotspot/deployment.yaml'); print(p.read_text().replace('${CPU_E2E_WORKLOAD_IMAGE}', os.environ['CPU_E2E_WORKLOAD_IMAGE']))" \
  | kubectl --context "$E2E_KUBE_CONTEXT" -n "$E2E_NAMESPACE" apply -f -
kubectl --context "$E2E_KUBE_CONTEXT" -n "$E2E_NAMESPACE" rollout status deployment/phase65-cpu-hotspot
```

workload 固定单副本、`Recreate`、非 root、只读根文件系统。发布前确认 service label 与 `E2E_SERVICE_NAME` 一致，并且恰好一个 Pod 为 Ready。

三个容易踩的耦合（都由 `tests/test_release_manifest_contract.py` 守住）：

- **ENTRYPOINT 必须用 `-cp <jar> <主类>` 启动，不能用 `-jar`**：readiness 探针 grep 的是主类名，而 `java -jar` 不会把主类写进 argv，Pod 会永远 NotReady，harness 停在 `ready_java_pod_not_unique`。
- **镜像必须自带 `/app/arthas/arthas-boot.jar`**：只读根文件系统下平台无法在运行时投递 Arthas，缺了就 attach 失败。构建时从仓库内 `tools/arthas/arthas-boot.jar` COPY 进去，因此构建上下文必须是仓库根。
- **`/tmp` 必须是 emptyDir 且 `HOME=/tmp`**：Arthas attach 日志、JVM hsperfdata 与 profiler 产物（`/tmp/arthas-profiler-*`）全写在 `/tmp`，只读根下不给挂载点就会失败。

探针与 harness 都 exec `ps`，镜像已显式安装 `procps`，不依赖基础镜像是否恰好自带。

## 5. Arthas 与平台前置

在运行 harness 前验证：

1. 平台 `/api/health` 返回 READY。
2. 平台部署为单实例。
3. 目标 Java Pod 唯一 Ready，容器内存在 Java 进程。
4. 平台用户有权访问目标 scope。
5. MCP/能力注册包含并允许：
   - `jvm_dashboard`
   - `thread_top`
   - `thread_stack`
   - `jvm_info`
   - `profiler_cpu`
6. Task Center 能真实执行 Arthas 命令。
7. Profiler 能生成可通过公共 API 下载的 collapsed 产物与解析事实 sidecar。

缺少任一项时，不得注入 mock runner；harness 应生成 `BLOCKED` manifest 并退出 `2`。

## 6. 执行

```bash
python tools/check_python_runtime.py
make e2e-cpu-real
```

harness 只允许：

- 使用 `kubectl` 检查目标快照；
- 使用公共 HTTP API 登录和操作 Agent session；
- 通过公共 artifact endpoint 下载 collapsed 产物。

不得导入产品数据库层、直接查询 `task_logs`、monkeypatch 执行器或替换 fake transport。

## 7. 固定验收不变量

固定计划顺序：

```text
jvm_dashboard -> thread_top -> thread_stack -> jvm_info -> profiler_cpu
```

必须满足：

- 前四步低风险自动执行并各自产生真实 run。
- Profiler 为中风险，固定 `duration=30`、`event=cpu`，停在 `needs_confirmation`。
- 确认请求 body 为空对象；服务端重读 persisted action。
- 重复确认返回同一 Profiler `run_id`，不创建第二个 run。
- `task_logs.id == API run_id == Evidence.run_id/source run ref`。
- Profiler 产生非空、可解析的 collapsed 产物；harness 从确认响应取得 `profiler_task_id`，并通过公共 `/api/profile/<profiler_task_id>/download` 下载，禁止把 Evidence 内部 `data/profiler/...` 路径当作 URL。harness 用 `services/evidence_parsers` 解析该产物，并要求 top self 方法命中 `E2E_EXPECTED_HOT_METHOD_REGEX`，解析事实以 `artifacts/cpu-profile-facts.json` 入 bundle。
- thread stack、Evidence 或报告中命中固定热点方法。
- 报告响应必须从 `report.report_json` 解包，并分离 `facts`、`inferences`、`unresolved_items`；每个 fact 有 Evidence source。报告投影与 `report_json` 的 `generation_mode` 都必须是 `model_gateway`，且两层 `version` 都必须为 `1`；确定性兜底报告、非首版报告、无 Evidence 来源的 fact，以及未在 facts 中命中固定热点方法的报告均判定为 `FAIL`。
- stable service scope 下，harness 调用 `/memory-candidates` 两次验证候选始终为 `pending_review`、同一 candidate ID 且第二次不重复追加；不得自动 confirmed。
- 公共输出和 bundle 不含 password、secret、token、authorization、cookie 或 connection id。

## 8. Evidence bundle

默认写入：

```text
$E2E_EVIDENCE_DIR/<UTC timestamp>/
```

至少包括：

- Kubernetes Pod snapshot
- session / analysis / plan
- events / Evidence / report
- Profiler collapsed 产物与解析事实 sidecar
- `manifest.json`

复核哈希：

```bash
python -c "from pathlib import Path; from tools.collect_release_evidence import verify_manifest; p=sorted(Path('$E2E_EVIDENCE_DIR').glob('*/manifest.json'))[-1]; assert verify_manifest(p); print(p)"
```

字段与保存规则见 `phase65-evidence-bundle-schema.md`。

## 9. BLOCKED 排查

常见 reason code：

- `prerequisites_missing`
- `platform_unreachable`
- `platform_not_ready`
- `kubernetes_unavailable`
- `ready_java_pod_not_unique`
- `java_process_unavailable`

`BLOCKED` 表示没有足够真实证据，不是产品 PASS。补齐外部条件后重新运行，不得手工编辑 manifest 的状态。
