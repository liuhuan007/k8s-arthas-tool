# AgentScope 2.x 单角色真实运行链设计

> 状态：P0 实现与最终复核修复完成（2026-07-21）。
>
> 版本基线：Python 3.11+、`agentscope==2.0.4.post1`。

## 1. 目标

在不改变现有安全执行权威的前提下，把当前仅支持外部 `analysis_driver` 的 AgentScope 兼容壳，升级为真正运行 AgentScope 2.x `Agent` 的单角色分析链：

```text
AgentCoordinator
  -> AgentScopeRuntimeAdapter
  -> AgentScopeAgentFactory
  -> agentscope.agent.Agent
       + ModelGatewayChatModel
       + Toolkit(empty)
       + AgentState
       + ModelConfig
       + ContextConfig
       + ReActConfig(max_iters=1)
  -> Model Gateway
  -> DiagnosisRoleRuntime strict normalization
  -> DiagnosisRoleResult
```

该链路用于诊断角色分析、假设生成和声明式 capability proposal，不获得真实工具执行权限。

## 2. 已确认的部署方向

采用 **同进程、可选安装、分析-only、服务端可信配置启用** 的 P0 方案。

- 基础平台仍可不安装 AgentScope。
- Docker 继续通过 `INSTALL_AGENTSCOPE=true` 可选安装精确版本。
- 服务端配置 `AGENT_ROLE_RUNTIME=builtin|agentscope` 决定诊断角色运行时，默认 `builtin`。
- HTTP 请求、Agent 输入、诊断角色配置和 Session metadata 均不能切换运行时。
- 显式选择 `agentscope` 后，依赖、模型配置、输出或运行时不合规时 fail closed，不回退 `builtin`。
- 每个角色委派任务创建独立 Agent、Model adapter 和 AgentState，不跨用户、Session 或诊断角色复用状态。
- P2 再评估独立 Worker/Kubernetes 隔离运行时，本阶段不引入 IPC、远程状态同步和 Worker 调度。

## 3. 当前状态与已关闭差距

截至 2026-07-21，P0 单角色真实运行链已经实现并完成最终复核修复：

- `AgentCoordinator` 保持确定性诊断角色路由、权威 `AgentDelegationTask.id` 校验、任务持久化和统一失败语义，并通过仅服务端可达的适配器边界把该任务 ID 传给 AgentScope 完成日志。
- `AgentScopeRuntimeAdapter` 清洗 context、移除任何调用方提供的任务标识、复制 capability descriptors，并复用 `DiagnosisRoleRuntime.normalize_external_output()`；公共 `DiagnosisRoleRuntimeAdapter.analyze(role, context, capabilities)` 契约保持不变。
- 可信服务端配置 `AGENT_ROLE_RUNTIME=agentscope` 已接入 Coordinator/API 构造；请求、Session metadata、模型输出和诊断角色 YAML 均不能选择运行时或提供权威任务 ID。
- `AgentScopeAgentFactory` 在导入任何 `agentscope.*` 模块前先读取并精确校验 distribution 版本，只允许通过已认证运行时契约验证的 `2.0.4.post1`。
- 生产路径真实创建每任务独立的 `agentscope.agent.Agent`、`ModelGatewayChatModel`、空 `Toolkit`、`AgentState`、`ModelConfig`、`ContextConfig` 和 `ReActConfig(max_iters=1)`。
- Model Gateway 继续统一管理用户模型配置、密钥解密、Provider、重试、结构化输出和 usage；AgentScope 对象图只持有无状态 bounded completion port 和空 `ModelGatewayCredential`。
- 已有真实 `Agent.reply()`、双 session 身份隔离、递归 authority object-graph、版本导入 sentinel、权威任务键日志和文档一致性测试。

完整 Skill package、只读 SkillViewer、LocalWorkspace/full-directory digest、live MCP、P1 team API 和 P2 isolated worker 仍按第 12–14 节保持 deferred，不属于本次完成范围。

## 4. 核心组件

### 4.1 `AgentRuntimeSettings`

新增只读服务端配置对象，统一解析并校验：

- `AGENT_ROLE_RUNTIME`：`builtin` 或 `agentscope`，默认 `builtin`。
- `AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS`：单角色分析超时，默认 90 秒，限制在 10–300 秒。
- `AGENTSCOPE_MODEL_CONFIG_ID`：可选的服务端固定模型配置 ID；未设置时使用当前用户默认启用模型。

配置只在服务端启动或 Coordinator 工厂创建时读取。请求体不得覆盖这些值。

### 4.2 `ModelGatewayCompletionPort`

定义最小模型调用端口，供 AgentScope ChatModel adapter 使用：

```text
complete(
  messages,
  user_id,
  config_id,
  response_schema,
  metadata
) -> ModelResponse
```

约束：

- 输入和输出只能是平台稳定模型契约和普通数据。
- 不提供 Provider、ConfigRepository、数据库、credential、API key 或通用 Gateway 方法。
- 默认实现本身不保存 Gateway 或数据库对象，只在 `complete()` 调用栈内通过平台生命周期入口取得 Model Gateway，调用 `ModelGateway.complete(ModelRequest, user_id)` 后立即释放局部引用。
- `ModelRequest.tools` 永远为 `None`。
- 模型配置与密钥仍由 Model Gateway 按用户权限解析，AgentScope 不接触密钥。

### 4.3 `ModelGatewayChatModel`

新增 AgentScope `ChatModelBase` 子类，职责仅限 AgentScope 消息与 Model Gateway 文本模型契约的转换。

行为：

- 使用无密钥的 `ModelGatewayCredential` 占位凭据对象，凭据对象不保存 Provider secret。
- `stream=False`，P0 只使用完整响应，避免 Flask 同步请求中引入跨线程流式生命周期。
- 将 AgentScope `SystemMsg`、`UserMsg`、`AssistantMsg` 的 TextBlock 转成 Model Gateway `role/content`。
- 拒绝 DataBlock、ToolCallBlock、ToolResultBlock 和其他非文本内容。
- 只要 AgentScope 传入非空 `tools` 或 `tool_choice`，立即 fail closed。
- 请求携带诊断角色 `output_schema`，由 Model Gateway 完成结构化校验。
- 优先读取 `ModelResponse.raw_metadata.structured`，序列化为规范 JSON 文本写入 AgentScope `ChatResponse`。
- 将安全的 token usage 映射为 AgentScope `ChatUsage`。
- Provider key、model name 和 finish reason 只进入安全模型 metadata；不进入 Prompt 和公共 Evidence。

### 4.4 `AgentScopeAgentFactory`

工厂负责真实 AgentScope 对象装配，不负责诊断角色路由、模型配置解密或真实动作执行。

每次角色委派任务创建：

```text
Agent(
  name=role.role_key,
  system_prompt=DiagnosisRoleRuntime.render_prompt(role) + P0 output guard,
  model=ModelGatewayChatModel(...),
  toolkit=Toolkit(
    tools=[],
    skills_or_loaders=[],
    mcps=[],
    tool_groups=[],
  ),
  state=AgentState(session_id=task/session-derived id),
  model_config=ModelConfig(max_retries=0),
  context_config=ContextConfig(),
  react_config=ReActConfig(max_iters=1),
)
```

工厂必须：

- 延迟导入 AgentScope，保证基础环境 import-safe。
- 校验运行时版本严格等于 `2.0.4.post1`。
- 校验 `Agent`、`Toolkit`、`AgentState`、`ModelConfig`、`ContextConfig`、`ReActConfig` 和消息类型存在。
- 不把工厂加入 `backend.agent.__init__` 的 eager import 路径。
- 不接受用户提供的 Python class、module path、factory path 或 runtime adapter path。

### 4.5 `AgentScopeRuntimeAdapter`

保留现有清洗、复制和 strict normalization 边界，将默认执行方式从外部 driver 改为真实工厂。

执行步骤：

1. 校验诊断角色为 published、context 为普通数据、capability descriptors 只包含声明式引用。
2. 使用 `DiagnosisRoleRuntime.sanitize_context()` 清洗上下文。
3. 构造单次用户输入：

```json
{
  "problem": "...",
  "context": {},
  "available_capabilities": [],
  "required_output_schema": {}
}
```

4. 工厂创建真实 AgentScope Agent。
5. 使用 `asyncio.wait_for(agent.reply(UserMsg(...)), timeout)` 执行一次回复。
6. 只读取最终 Msg 的文本内容，禁止接受 tool call、data 或 live object。
7. 将 JSON 文本交给 `DiagnosisRoleRuntime.normalize_external_output()`。
8. 任一阶段异常均返回安全 `DiagnosisRoleResult.failed()`，不泄露 Prompt、密钥、内部栈或原始 Provider 响应。

为兼容既有测试和内部扩展，`analysis_driver` 可暂时保留为显式测试/兼容入口，但生产 Coordinator 创建 AgentScope runtime 时不再要求或注入 driver。后续单独清理该兼容入口。

## 5. Toolkit 与执行权边界

P0 使用真实 `Toolkit`，但基础 tool group 为空：

- 不注册 Python function tool。
- 不注册 SkillLoader 或 SkillViewer 可见 Skill。
- 不注册 MCPClient。
- 不注册 shell、kubectl、Arthas、Task Center、ActionExecutor 或 Evidence writer。
- capability descriptors 作为 Prompt 中的只读数据提供。
- capability proposal 通过最终结构化输出的 `capability_requests` 字段表达。

这样可以证明真实 AgentScope Agent/Toolkit 链已经运行，同时不会要求 Model Gateway 支持 LLM tool calling，也不会形成第二条执行链。

所有真实动作继续唯一经过：

```text
CapabilityRegistry
  -> SafetyGate
  -> ActionExecutor
  -> Task Center
  -> task_logs.id（对外 run_id）
  -> Evidence
```

## 6. 运行时选择与 API 集成

### 6.1 可信选择

新增 Coordinator 构建入口：`build_agent_coordinator(...)`。

- 读取 `AgentRuntimeSettings`。
- `builtin`：保持现有 `BuiltinDiagnosisRoleRuntimeAdapter` 行为。
- `agentscope`：创建 `AgentScopeRuntimeAdapter`、`AgentScopeAgentFactory` 和受限 completion port。
- API 只调用该构建入口，不读取请求中的 runtime 字段。

### 6.2 用户模型配置

P0 模型选择规则：

1. 若服务端配置了固定 `AGENTSCOPE_MODEL_CONFIG_ID`，仍必须按当前 `ContextBundle.user_id` 校验所有权和启用状态。
2. 否则使用当前用户的默认启用模型配置。
3. 无可用配置时角色委派任务失败，并生成安全错误状态。
4. P0 不允许请求体或诊断角色 YAML 指定模型配置 ID。

### 6.3 API 兼容

- 不新增用户可见的 runtime 切换参数。
- 现有 `/api/agent/sessions/{session_id}/...` 契约保持不变。
- `role_start`、`role_result` 事件和任务持久化结构保持不变。
- AgentScope unavailable、timeout 和 model failure 都表现为既有 failed DiagnosisRoleResult，不改变 HTTP 主契约。

## 7. 状态与生命周期

- AgentState 每个 AgentDelegationTask 新建，不跨请求缓存。
- AgentState session ID 由平台 task/session identity 派生，不接受模型输入。
- P0 不启用 LocalWorkspace、Offloader、长期 Memory 或 context 恢复。
- P0 单轮、`max_iters=1`、空 Toolkit，不产生等待确认或外部执行事件。
- Flask 同步请求中使用受控 `asyncio.run()`；发现已有 event loop 时 fail closed，不嵌套运行。
- 超时后取消 Agent reply，并返回统一失败结果。

## 8. 安全与错误处理

必须保持以下不变量：

- Prompt、context 和 capabilities 都经过 defensive copy 与 unsafe-key 过滤。
- AgentScope 对象图不含 Provider credential、明文 API key、Model Gateway、数据库连接、执行器和 Evidence writer；仅允许无密钥的 `ModelGatewayCredential` 类型占位对象满足 AgentScope 基类契约。
- 受限 completion port 不提供任意 Gateway/Provider 调用能力。
- Model adapter 拒绝 tools、tool_choice、非文本消息和非结构化最终结果。
- 模型输出必须通过 Model Gateway schema 校验和 DiagnosisRoleRuntime 二次严格校验。
- 显式选择 AgentScope 后禁止静默回退 builtin。
- 日志和公共事件不记录 system prompt、完整 context、原始模型响应或内部 reasoning。
- 错误对用户统一为安全失败语义；详细异常只进入受控服务日志，并执行 secret redaction。

## 9. 可观测性

复用现有能力：

- Model Gateway UsageTracker 记录 provider、model、config、user、耗时、usage 和成功状态。
- `agent_delegation_tasks` 记录 pending/running/completed/failed 生命周期。
- Session Store 继续写入 `role_start` 和 `role_result`。

新增结构化服务日志字段：

- `runtime=agentscope`
- `agentscope_version`
- `session_id`：由服务端对原 Session ID 计算的固定长度 opaque 标识。
- `task_key`：仅服务日志使用，值来自 Coordinator 校验后的 `AgentDelegationTask.id`，格式为固定长度 `task-<24 lowercase hex>`；不得从请求、Session metadata、模型输出或诊断角色 YAML 读取，也不得进入 Prompt/模型 payload。
- `role_key`
- `duration_ms`
- `status`
- `failure_category`：dependency/config/timeout/model/output/internal

日志不得包含 Prompt、API key、完整 context 或原始输出。

## 10. 测试策略

### 10.1 单元测试

- 服务端 runtime 配置只接受 builtin/agentscope，非法值 fail closed。
- HTTP/request payload 不能切换 runtime。
- Model Gateway ChatModel 正确转换纯文本消息、结构化结果和 usage。
- ChatModel 收到 tools、tool_choice 或非文本 block 时拒绝。
- Factory 在导入任何 `agentscope.*` 模块前精确校验 AgentScope distribution 版本和必要符号。
- 每个任务创建独立 Agent、Model adapter、Toolkit、AgentState、ModelConfig、ContextConfig 和 ReActConfig，不复用用户状态。
- timeout、无默认模型、模型异常和 schema 异常均产生安全 failed result。
- AgentScope 模式不回退 builtin。

### 10.2 真实 AgentScope 集成测试

使用已验证的 `2.0.4.post1` runtime 与 fake Model Gateway：

- 真实创建 `agentscope.agent.Agent`。
- 真实创建空 `Toolkit`、`AgentState`、`ModelConfig`、`ContextConfig` 和 `ReActConfig`。
- 真实调用 `Agent.reply()`。
- fake Gateway 返回符合 role schema 的结构化结果。
- 断言得到 completed `DiagnosisRoleResult`。
- 断言 Gateway 请求 `tools is None`。
- 通过 allowlisted recursive object-graph 断言默认 factory/session/Agent/model/Toolkit/state/config/`ModelGatewayCredential`/bounded port 不可达 Provider secret、raw Model Gateway、database/repository、executor、MCPClient、Evidence writer、live Skill/tool callback 或其他执行权威；`ModelGatewayCredential` 必须为空密钥对象。

未提供可选 runtime/wheel 的环境允许 artifact-dependent 集成测试 skip；基础单元测试必须始终执行。

### 10.3 回归测试

- builtin 默认路径行为不变。
- API、Session Event、任务持久化和报告链既有测试继续通过。
- AgentScope runtime 的旧 driver 兼容测试继续通过，直到后续兼容清理计划执行。

## 11. 验收标准

- [x] `AGENT_ROLE_RUNTIME=agentscope` 时真实实例化并调用 AgentScope 2.x `Agent.reply()`。
- [x] Agent 使用 Model Gateway-backed `ChatModelBase`，模型配置和密钥仍由 Model Gateway 管理。
- [x] Agent 使用真实空 Toolkit、独立 AgentState、ModelConfig、ContextConfig 和 `ReActConfig(max_iters=1)`。
- [x] AgentScope 模式不要求外部 analysis_driver。
- [x] API 请求不能选择或注入 runtime/factory/model adapter。
- [x] 无 live MCP、Skill、executor、database、Provider credential/API secret 或 Evidence writer 进入 Agent/Toolkit/state。
- [x] capability proposal 仅以 strict `capability_requests` 输出表达。
- [x] AgentScope 缺失、配置缺失、超时或输出异常时 fail closed，且不回退 builtin。
- [x] builtin 默认路径及现有公共 API 保持兼容。
- [x] 真实 AgentScope 集成测试、Model Gateway 边界测试、Coordinator 测试和相关 API 测试通过。

## 12. 非目标

- 不实现多诊断角色 Team API。
- 不实现独立 Worker 或 Kubernetes AgentScope runtime。
- 不向 AgentScope 直接暴露 live MCP。
- 不实现完整 Skill 目录导入。
- 不启用 LocalWorkspace、长期 Memory、Offloader 或跨 Session AgentState 恢复。
- 不修改 Task Center、SafetyGate、Evidence 或数据库 Schema。
- 不增加用户可见的 runtime 切换功能。

## 13. 后续阶段

完成本设计后依次推进：

1. 完整 Skill package 导入、provenance 和全目录 digest。
2. 受控只读 SkillViewer 集成。
3. P1 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay` 评估。
4. P2 独立 Worker/Kubernetes 隔离运行时、健康检查、熔断和横向扩展。

## 14. Task 5 Completion Boundary

Task 5 proves only the P0 single-role runtime and its bounded Model Gateway path. Full Skill package import, read-only SkillViewer integration, LocalWorkspace/full-directory digest integration, live MCP integration, P1 `SubAgentTemplate + TeamCreate + AgentCreate + TeamSay`, and the P2 isolated worker remain deferred. No deferred capability enters the real `Toolkit`, `AgentState`, AgentScope graph, or the unique `CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence` execution chain.
