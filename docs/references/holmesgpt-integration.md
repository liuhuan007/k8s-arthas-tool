# HolmesGPT 集成参考（外部 Agent 接入）

对应任务书（[`docs/plans/2026-11-22-proactive-diagnosis-architecture-and-tasks.md`](../plans/2026-11-22-proactive-diagnosis-architecture-and-tasks.md)）[§2.2](../plans/2026-11-22-proactive-diagnosis-architecture-and-tasks.md#22-agent-间通信与-mcp-上下文开放架构内置-agent-外部-agent-共用底座) 的
「外部 Agent 领单分析 → 统一 Feedback 契约回传」路径。平台侧事实已在代码中核实
（2026-11-24）；2026-11-26 又用 HolmesGPT 0.47.0（MCP 1.30.0）自身加载器和
`RemoteMCPTool._invoke_async` 完成原生工具调用闭环，未调用 LLM、未使用模型密钥。

## 结论

可行。HolmesGPT 支持把任意 MCP Server 作为 toolset，本平台的 `arthas-diagnosis`
MCP Server（[`services/mcp_server.py`](../../services/mcp_server.py)，21 个工具，含 4 个为外部 Agent 设计的
`diagnosis_*` 工具）可直接被其消费。工具发现与参数传递无需为 HolmesGPT 新增适配代码；
分析回传已补齐到平台版本化报告的桥接。

已验证的是工具发现、参数传递、stdio 通信、证据拉取、结论回传和持久化治理；
**尚未证明** HolmesGPT + 真实模型的自主根因分析质量，也不等于 C3 的真实集群报告验收。

## 平台侧现状（已核实）

| 表面 | 位置 | 内容 | 适用 |
|---|---|---|---|
| stdio MCP Server | `python services/mcp_server.py` | 21 个工具：采集类 17 个 + `diagnosis_list_sessions` / `diagnosis_get_evidence_bundle` / `diagnosis_get_scope_context` / `diagnosis_submit_analysis` | 同机/可信环境，或经 Supergateway 转 HTTP |
| REST 形 shim | `/api/mcp/v1/tools`、`/call` | 会话 + token 鉴权，按 token allowlist 过滤工具；`diagnosis_*` 不要求存活 Pod；受治理 `profiler_cpu` 复用持久化动作与 Task Center，不解析实时连接；其他采集类工具仍需实时目标 |
| token 代理 | `/mcp/<token>`、`/mcp/<token>/sse`、`/message[s]` | 平台 Evidence Hub 与受治理 CPU 采样在本地执行；其他 native 工具转发 Pod 内 Arthas；不是所有工具都只是 Arthas 转发 |

`/mcp/<token>` 的 `diagnosis_*` 与 `profiler_cpu` 属于平台本地工具面；其他 native 工具可能转发到 Pod 内 Arthas。外部 Agent 取证优先使用四个 `diagnosis_*` 工具。

## 接入路径

### A. stdio（仅限显式配置可信租户的同机 PoC）

stdio 不再接受请求体 `user_id`。未配置可信身份时，四个 `diagnosis_*` 工具返回
`trusted_identity_required`，不会读取 Evidence Hub。仅在同机、单租户可信环境中显式设置
`MCP_STDIO_USER_ID` 与 `MCP_STDIO_REGISTRATION_ID`（均为正整数）；多租户或服务端部署应使用
HTTP token 代理，不要用 stdio 环境变量代替服务端鉴权。

HolmesGPT CLI 的 `~/.holmes/config.yaml`：

```yaml
mcp_servers:
  arthas_diagnosis:
    description: "K8s Arthas 诊断平台：治理化采集、结构化事实、诊断会话证据包"
    config:
      mode: stdio
      # 必须是装了 mcp>=1.0,<2 与平台依赖的解释器。裸 `python` 若已装 mcp 2.x
      # 会在启动即崩（AttributeError: ... no attribute 'list_tools'，本机实测）。
      # 例：专用 venv（python -m venv --system-site-packages 后 pip install "mcp>=1.0,<2"）。
      command: "/path/to/mcp1x-venv/bin/python"
      # Windows 建议填写 services/mcp_server.py 的绝对路径，避免 Holmes 工作目录差异。
      args: ["/absolute/path/to/services/mcp_server.py"]
      env:
        DB_FILE: "/path/to/arthas.db"        # 平台会读证据并写回传事件，不是只读用途
        SECRET_KEY: "{{ 与平台一致 }}"        # 模型凭据解密需要；不提供则跳过
        PYTHONUTF8: "1"                     # Windows 下避免中文 scope/JSON 编码异常
        PYTHONIOENCODING: "utf-8"
        MCP_STDIO_USER_ID: "1"                # 仅可信单租户 PoC；多租户改用 HTTP token
        MCP_STDIO_REGISTRATION_ID: "1"        # 审计来源标识，不是认证凭据
      health_check_tool: diagnosis_list_sessions  # config 内；以空参数调用，验证连接可用
    allowed_tools:                            # 客户端侧再收窄一次（fnmatch）
      - diagnosis_*
    llm_instructions: >
      用 diagnosis_list_sessions 发现待分析会话；用 diagnosis_get_evidence_bundle
      拉取脱敏证据包（*_facts）做根因分析；结论必须经 diagnosis_submit_analysis
      回传，且 supporting_evidence_ids 只能引用证据包中真实存在的 evidence_id。
      不要绕过证据包直接对生产 Pod 发起采样。
```

运行前提：该环境装的是 **`mcp>=1.0,<2`**（[`requirements.txt`](../../requirements.txt) 已钉住——`create_mcp_server`
用的是 1.x 的 `Server` 装饰器 API，2.x 移除了该 API，启动即崩；移植 2.x 属框架大版本决策），
且 `DB_FILE` 指向合规数据库（平台对漂移库 fail-closed，见 P0-02）。stdio 面已在本机用
MCP 官方客户端完成端到端握手验证（2026-11-24）：`initialize` → `tools/list`（21 工具） →
实调 `diagnosis_list_sessions` 返回合法 JSON。

#### HolmesGPT 0.47 原生调用实测（2026-11-26）

测试使用独立的 `holmes-047.db`，通过 HolmesGPT 自己的
`load_toolsets_from_file()` 和 `RemoteMCPTool._invoke_async()` 调用平台，而不是另写 MCP 客户端：

| 验证项 | 结果 |
|---|---|
| toolset 状态 | `ENABLED` |
| 平台列出 / Holmes 保留 | 21 / 4；日志为 `allowed_tools kept 4 of 21 tools` |
| `diagnosis_list_sessions` | `SUCCESS`，发现 fixture 会话 |
| `diagnosis_get_evidence_bundle` | `SUCCESS`，`evidence_ids=["ev-real-1"]` |
| `diagnosis_get_scope_context` | `SUCCESS`，返回 fixture scope 对应的 scope key |
| `diagnosis_submit_analysis` | `SUCCESS`，真实证据进 verified，伪造证据进 unverified |
| 落库复核 | `agent_source=external_mcp`；`requires_human_decision=true`；建议动作 `requires_human_confirmation=true` |

Windows 自定义 toolset 文件可用 `CUSTOM_TOOLSET_LOCATION` 指定，值必须是**单个 YAML 文件路径**，
不是目录；子进程环境同时设置 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`。

排错要点：HolmesGPT 0.47 的 `toolsets_status.json` 只序列化
`name/status/enabled/type/path/error`，**不包含 tools 或工具数量**。缺失 `tools` 字段不能解读为
“发现 0 个工具”；应查 MCP 加载日志中的 `kept N of M tools` 或直接检查加载后的
`toolset.tools`。`health_check_tool` 位于 stdio 的 `config` 内，不是 toolset 顶层字段；它会以空参数
调用指定工具，因此必须选择无必填参数且无副作用的工具。

### B. K8s/服务端：Supergateway 包装 或 平台原生 HTTP 端点

- HolmesGPT 官方对 stdio 在 K8s 的方案是 [Supergateway](https://github.com/supercorp-ai/supergateway)：
  独立 Pod 把 stdio 转成 `streamable-http`，Holmes 用 `mode: streamable-http` + `url` 连接。
- 平台原生 HTTP token 代理已实现（`/mcp/<token>`）；Supergateway 仍是纯 stdio 客户端在 K8s 中的可选包装方案。

## 回传闭环（Feedback 契约）

`diagnosis_submit_analysis` 字段与平台校验（[`services/agent_harness/evidence_hub.py`](../../services/agent_harness/evidence_hub.py)）：
`session_id` + `agent_name`（外部 Agent 标识）+ `summary` / `root_cause` /
`hypotheses` / `inferences` / `recommendations` + `supporting_evidence_ids`
（平台按会话内真实 Evidence 校验：命中的进 `verified_evidence_ids`，**伪造/过期的
进 `unverified_evidence_ids` 隔离，不会混入已验证集**）+ `suggested_actions`
（每项必须是 `{execution_source, source_id, params, reason}`，仅声明受治理能力；
`params` 含 command/sql 等危险键会被整条丢弃；落库时强制
`requires_human_confirmation=true`，人工确认后才执行）。

等价 REST：`POST /api/agent/sessions/<session_id>/feedback`（[`api/agent.py`](../../api/agent.py)，登录态）。

回传事件持久化后，若会话已有报告，`EvidenceHub` 会调用 `ReportWriter.regenerate()` 生成新版本；
尚无报告时返回 `report_status=not_generated`，不会创建残缺报告。外部文本只投影到 `inferences`，
保留 `external_mcp:<agent_name>` 来源与当前计划内的证据引用，不改写 `facts` 或确定性
`correlation_inferences`；无有效引用的结论进入 `unresolved_items`。REST 与 MCP 响应均返回
`report_status`、`report_id`、`report_version`。报告刷新失败时事件仍保留，响应不暴露 provider 错误详情。

**工具调用闭环已实测（2026-11-24 官方 MCP 客户端；2026-11-26 HolmesGPT 0.47 原生工具路径）**：
`diagnosis_get_evidence_bundle` 拉回含 `ev-real-1` 的证据包；随后以
`["ev-real-1","ev-fabricated-2"]` 回传 → `verified=["ev-real-1"]`、
`unverified=["ev-fabricated-2"]`、合法 suggested_action 保留 1 条；未知会话则返回结构化
`{"ok": false, "error": "session not found..."}`，不崩溃。即「外部 Agent 无法把伪造证据洗入
已验证集」这条治理属性经真实调用成立。

## 治理边界（接入前必读）

1. **stdio 身份必须显式配置**——未设置 `MCP_STDIO_USER_ID` 与
   `MCP_STDIO_REGISTRATION_ID` 时 Evidence Hub 失败关闭；设置后仅访问该单一租户。
   服务端白名单与多租户隔离必须走 HTTP token 面；MCP over HTTP 的 `resources/list` /
   `resources/read` 按 Token 用户作用域校验证据资源。
2. HolmesGPT 自带的 `kubernetes` 等 toolset 会绕过平台治理链直连集群，
   建议只启用本平台 toolset，把取数约束在平台已治理的证据内。
3. HolmesGPT 用自己的 LLM 配置，不走平台 model gateway；结论一律按
   `external_mcp` 来源入库，不混入内置角色输出（P0-09 分层）。
4. 集群/服务名含中文时平台侧 scope 匹配依赖 437dab6 的修复（UTF-8 字节比较），
   升级到该提交之后的版本再接入；计划阶段的 memory 目录段校验同样依赖 5504ae5。
5. REST shim 已分离稳定作用域校验与实时目标解析：工具发现、`diagnosis_*` 和受治理 `profiler_cpu` 不依赖 Pod；其他采集类工具在目标缺失/解析失败时返回 409 + `mcp_scope_target_unavailable`，越权为 403 + `mcp_scope_forbidden`，无效稳定作用域为 409 + `mcp_scope_invalid`，不会降级或回传 500。
6. **CPU 采样与线程转储均需治理确认**：MCP `profiler_cpu` 和 `thread_dump` 只接受持久化 `session_id` / `action_id` 与确认位；用户和 registration 身份由认证传输层注入，ActionExecutor 在锁内匹配 `registration_id:tool_name`，随后复用 SafetyGate、Task Center `run_id`、Evidence 和幂等重放。Task Center 内部采样适配器仅允许进程内受信 Agent 执行上下文和完整持久化动作引用，通用 `mcp_tool` 请求不能伪造该边界。线程转储限定 `thread-concurrency-role` 角色。其他 MCP 采集分支仍未统一接入该链；HolmesGPT 当前应只使用四个 `diagnosis_*` 工具取证和回传。

## 未就绪项

- 触发方向（平台 → HolmesGPT 自动领单）：通用 `evidence_bundle_ready` Webhook 已实现，
  但 HolmesGPT 自动领单的专用 webhook / SSE 尚未实现；目前只能 `holmes ask` 手动触发，
  或由外部告警源（AlertManager 等）触发。
- HolmesGPT 侧版本需支持 `mcp_servers` 新格式（url/config 分节）、stdio `config` 与 `allowed_tools`；
  本次实测版本为 0.47.0。
- 尚需用 HolmesGPT 配置的真实模型执行一次 `holmes ask`，验证模型会选择工具、正确引用证据并生成
  可用分析；本次无 LLM 调用，不能替代 C3 的诊断质量验收。
- Windows 上曾观察到 LiteLLM 拉取远端价格表及无关内置 toolset 报代理 URL
  `Invalid port: ':1]'`。Arthas MCP toolset 的四个调用不受影响；该问题属现有代理/uv 环境，
  不在本集成修复范围内。
