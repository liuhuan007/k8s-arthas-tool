# K8s Arthas 智能诊断平台 — 安全与审计


**文档版本**: v1.0
**创建日期**: 2026-05-23
**状态**: 设计完成

---

## 目录

1. [权限模型](#1-权限模型)
2. [危险命令分级](#2-危险命令分级)
3. [二次确认交互](#3-二次确认交互)
4. [敏感信息脱敏](#4-敏感信息脱敏)
5. [审计事件](#5-审计事件)
6. [外部链接安全](#6-外部链接安全)
7. [并发控制与生命周期管理](#7-并发控制与生命周期管理)

---

## 1. 权限模型

| 角色 | 权限范围 |
|------|---------|
| `admin` | 用户管理、集群管理、全部数据、审计查看、能力管理 |
| `user` | 按集群和命名空间授权访问目标，个人任务与工件另查归属 |

---

## 2. 危险命令分级

| 风险等级 | 命令示例 | P0/P1 策略 |
|---------|---------|-----------|
| 高危 | redefine, heapdump, vmtool, 无限制 watch | 二次确认、影响面提示、超时、审计 |
| 中危 | 无条件 trace、展开深度 > 3 的 watch | 次数/时长限制、参数校验、审计 |
| 低危 | thread, dashboard, jad, 只读文件查看 | 基础审计、授权校验 |

---

## 3. 二次确认交互

| 风险等级 | 确认方式 | 有效期 |
|---------|---------|--------|
| 高危 | 弹窗 + 输入 CONFIRM | 2 分钟 |
| 中危 | 弹窗 + 勾选"我了解影响范围" | 5 分钟 |
| 低危 | 无需确认 | - |

---

## 4. 敏感信息脱敏

- 后端通过 `SensitiveDataMasker` 统一处理命令输出
- 默认脱敏规则：Bearer Token、password、token、secret、authorization
- 结构化输出优先做结构化脱敏，无法解析时退回正则脱敏
- 脱敏失败不阻断诊断，但前端显示警告

---

## 5. 审计事件

### 5.1 基础审计事件

- 登录、登出、创建/禁用用户、分配集群
- Arthas connect/disconnect/exec 操作
- profiler start/stop/cancel/download
- Pod exec、文件读取/下载
- redefine 执行（含 class SHA256、执行人、审计信息）

### 5.2 Agent + 自定义Skill安全审计规则

#### 5.2.1 Agent工具调用审计

| 事件 | 审计内容 | 风险等级 |
|------|---------|---------|
| `agent.tool.call` | 工具名、参数、结果、用户ID | 中 |
| `agent.tool.denied` | 工具名、拒绝原因、用户ID | 高 |
| `agent.tool.error` | 工具名、错误信息、用户ID | 中 |

#### 5.2.2 Skill管理审计

| 事件 | 审计内容 | 风险等级 |
|------|---------|---------|
| `skill.create` | Skill名称、版本、创建人 | 低 |
| `skill.update` | Skill名称、版本、变更内容 | 中 |
| `skill.publish` | Skill名称、版本、发布人 | 高 |
| `skill.delete` | Skill名称、版本、删除人 | 高 |
| `skill.import` | 导入来源、Skill数量、导入人 | 中 |

#### 5.2.3 Skill执行审计

| 事件 | 审计内容 | 风险等级 |
|------|---------|---------|
| `skill.execute.start` | Skill ID、连接ID、参数、用户ID | 中 |
| `skill.execute.step` | 步骤号、命令、输出、状态 | 中 |
| `skill.execute.complete` | 执行结果、耗时、成功/失败 | 低 |
| `skill.execute.error` | 错误信息、步骤号、用户ID | 高 |

#### 5.2.4 审计日志格式

```json
{
  "event": "agent.tool.call",
  "timestamp": "2026-05-24T13:00:00Z",
  "user_id": 123,
  "user_name": "admin",
  "tool_name": "execute_capability",
  "params": {
    "capability_id": 456,
    "connection_id": "conn-xxx"
  },
  "result": {
    "status": "success",
    "run_id": "run-xxx"
  },
  "risk_level": "medium",
  "ip_address": "192.168.1.100",
  "user_agent": "Mozilla/5.0..."
}
```

#### 5.2.5 安全约束

| 约束 | 说明 |
|------|------|
| **Agent禁止任意命令** | Agent不能调用execute_kubectl、execute_arthas_command等 |
| **DSL禁止任意命令** | Skill DSL中的step_type只允许白名单类型 |
| **权限校验** | 所有Agent工具调用必须经过权限校验 |
| **审计完整** | 所有Agent工具调用必须写入audit_logs |
| **风险评估** | 高风险操作必须有二次确认 |

### 5.3 Agent + 自定义Skill安全边界

#### 5.3.1 自定义Skill安全规则

| 规则 | 说明 |
|------|------|
| **DSL不可信输入** | Skill DSL是用户输入，必须校验 |
| **发布前校验** | 校验step_type、命令白名单、参数schema、风险等级 |
| **权限控制** | draft/testing只能owner/admin dry-run，published才能同步到diagnosis_capabilities |
| **版本管理** | 发布后生成新版本，旧版本保留 |

```python
class SkillSecurityValidator:
    """Skill安全校验器"""
    
    def validate_before_publish(self, skill: Skill) -> tuple[bool, List[str]]:
        """发布前校验"""
        errors = []
        
        # 1. 校验DSL中的step_type
        for step in skill.dsl_steps:
            if step.type not in ALLOWED_STEP_TYPES:
                errors.append(f"禁止的step_type: {step.type}")
        
        # 2. 校验命令白名单
        for step in skill.dsl_steps:
            if step.type == 'arthas_command':
                if not self.whitelist.is_command_allowed(step.command):
                    errors.append(f"命令不在白名单: {step.command}")
        
        # 3. 校验参数schema
        if skill.parameters_schema:
            if not self._validate_json_schema(skill.parameters_schema):
                errors.append("参数schema格式错误")
        
        # 4. 校验风险等级
        if skill.risk_level == 'high':
            if not skill.requires_confirmation:
                errors.append("高风险Skill必须要求二次确认")
        
        return len(errors) == 0, errors
```

#### 5.3.2 Agent安全规则

| 规则 | 说明 |
|------|------|
| **Agent只能调用Gateway受控工具** | Agent不能直接调用kubectl/Arthas/shell |
| **每次tool call重新鉴权** | Agent不能持有持久权限 |
| **不能直接持有高危工具** | Agent不能持有kubectl/Arthas/shell工具 |
| **高危能力绑定确认** | 必须绑定 user + connection snapshot + source_id/revision + params_hash |
| **LLM输出默认脱敏** | 发送给LLM的输出先脱敏 |

```python
class AgentSecurityPolicy:
    """Agent安全策略"""
    
    def __init__(self):
        self.allowed_tools = [
            'execute_capability',
            'get_pod_status',
            'get_pod_metrics',
            'list_capabilities',
            'analyze_output'
        ]
        self.forbidden_tools = [
            'execute_kubectl',
            'execute_arthas_command',
            'execute_shell',
            'modify_connection',
            'delete_pod'
        ]
    
    def validate_tool_call(self, tool_name: str, user_id: int, 
                          connection_id: str, params: dict) -> tuple[bool, str]:
        """校验工具调用"""
        
        # 1. 检查工具是否在白名单
        if tool_name not in self.allowed_tools:
            return False, f"工具 {tool_name} 不在白名单"
        
        # 2. 检查工具是否被禁止
        if tool_name in self.forbidden_tools:
            return False, f"工具 {tool_name} 被禁止"
        
        # 3. 检查用户权限
        if not self._check_user_permission(user_id, tool_name):
            return False, "用户无权限"
        
        # 4. 检查连接权限
        if not self._check_connection_permission(user_id, connection_id):
            return False, "无权访问此连接"
        
        # 5. 高危能力需要二次确认
        if tool_name == 'execute_capability':
            capability_id = params.get('capability_id')
            if self._is_high_risk(capability_id):
                confirmation_hash = self._generate_confirmation_hash(
                    user_id, connection_id, capability_id, params
                )
                if not self._check_confirmation(confirmation_hash):
                    return False, "高危能力需要二次确认"
        
        return True, ""
    
    def _is_high_risk(self, capability_id: int) -> bool:
        """检查是否高危能力"""
        capability = db.fetch_one(
            "SELECT risk_level FROM diagnosis_capabilities WHERE id = ?",
            (capability_id,)
        )
        return capability and capability['risk_level'] == 'high'
```

#### 5.3.3 审计关联

每个 run 和 step 需要可关联到：
- **user**：执行用户
- **connection_snapshot**：执行时的连接快照
- **source_snapshot**：执行时的工具、脚本或诊断能力快照
- **params_hash**：参数哈希（用于高危能力确认，写入审计记录）

方案 C 直接在最终 Schema 创建 `task_logs.user_id/connection_snapshot_json/source_snapshot_json`，不使用 `ALTER TABLE` 增量补列。`params_hash` 与确认动作写入 `audit_logs.details`；`step_logs` 通过 `run_id` 关联 `task_logs`，不重复保存 user、connection 和来源字段。

---

## 6. 外部链接安全

- URL 仅允许 http/https 协议
- 打开新窗口使用 `noopener,noreferrer`
- iframe 内嵌默认关闭
- 管理员可配置上下文参数注入（`{cluster}`、`{namespace}`、`{pod}`）

---

## 7. 并发控制与生命周期管理

### 7.1 并发控制模型（P0）

多用户同时执行诊断能力时，需防止系统过载和 Pod 命令冲突：

```python
class DiagnosisExecutorPool:
    """诊断执行器线程池（并发控制）"""

    def __init__(self):
        self.global_pool = ThreadPoolExecutor(max_workers=10)  # 最多 10 个并发诊断
        self.pod_locks = defaultdict(threading.Lock)  # Pod 级别锁

    def execute(self, connection, capability, params, user_id):
        # 1. 检查全局并发数
        if self.global_pool._work_queue.qsize() >= 10:
            raise ConcurrencyError('系统繁忙，请稍后重试')
        # 2. 获取 Pod 级别锁
        pod_key = f"{connection.cluster_name}/{connection.namespace}/{connection.pod_name}"
        pod_lock = self.pod_locks[pod_key]
        if not pod_lock.acquire(blocking=False):
            raise ConcurrencyError(f'Pod {pod_key} 正在被诊断，请稍后')
        # 3. 提交到线程池
        ...
```

| 决策点 | 方案 | 理由 |
|--------|------|------|
| 全局并发数 | 10 | Arthas HTTP API 单 Pod 并发能力有限 |
| Pod 级别锁 | 互斥锁 | 防止多用户同时操作同一 Pod 导致命令冲突 |
| 超时控制 | 单步骤 60s | 防止慢命令阻塞线程池 |

### 7.2 连接生命周期管理（P0）

诊断执行过程中连接断开的处理：

```python
class ConnectionAwareExecutor:
    def execute_with_connection_guard(self, connection, capability, params):
        execution_id = str(uuid4())

        def on_connection_lost():
            db.update('task_logs', {
                'status': 'failed',
                'error_message': 'Arthas 连接已断开',
                'finished_at': datetime.now(),
            }, {'id': execution_id})
            if capability['category'] == 'scenario':
                self._rollback_scenario_steps(execution_id)

        ConnectionManager.register_listener(connection.id, on_connection_lost)
        try:
            return self._execute(connection, capability, params)
        finally:
            ConnectionManager.unregister_listener(connection.id, on_connection_lost)
```

前端连接断开时弹出对话框，引导用户重新建立连接。

### 7.3 能力版本管理（P1）

管理员修改诊断能力后，`diagnosis_capabilities.revision` 递增；新运行把 revision、命令/步骤、参数 Schema 和风险等级固化到 `task_logs.source_snapshot_json`。历史运行不维护重复的 `capability_version` 列。

### 7.4 权限模型与数据隔离（P0）

P0 不创建 `capability_user_groups`，也不在诊断能力表预留 group 可见性。已发布且 active 的平台能力对授权用户可见，能力创建、修改、停用和发布只允许管理员；普通用户仍受集群、Namespace 和运行记录所有者权限约束。

权限隔离规则：

| 维度 | admin | user |
|------|-------|------|
| 诊断能力 | 全部可见 + 可管理 | 可查看 active 能力，执行仍受集群和 Namespace 授权过滤 |
| 执行记录 | 全部可查 | 仅自身记录 |
| 异常事件 | 全部可查 | 仅自身集群 |
| 案例库 | 全部可管理 | 仅 verified 案例 |


## 8. 密钥与凭证管理（分级 / 轮换 / MCP Token / 模型 Key）

> 本节约来自历史设计归档（`docs/archive/output/安全设计.md` [§6](09-security-audit.md#6-外部链接安全)），经评审后并入当前安全权威。仅记录目标 schema 与红线，厂商/实例/版本以实际落地为准。

### 8.1 KMS/Vault 私网接入与职责

物理路径：业务 Pod -> Secret CSI / 工作负载身份 / 短期凭证 -> 对应环境运维/安全服务子网的 KMS/Vault 私网端点或企业 Vault 私网接入点。应用身份仅能读取/解密其环境和用途下的 secret/key；无创建主密钥、修改策略、导出 KEK、列举其他业务 Secret 或删除审计的权限。KMS/Vault 管理、应用使用、审计查看三类职责分离。

### 8.2 五类密钥分级、访问和轮换

| 标识 | 类别与对象 | 存储/注入 | 最小访问 | 轮换与吊销 |
| --- | --- | --- | --- | --- |
| K1-DB | 当前 SQLite 备份 DEK；未来外部数据库密码 | DEK 由 KMS/Vault KEK 包封；不写 ConfigMap | 备份/恢复作业只获指定 key 的 encrypt/decrypt | DEK 每备份批次或最长 90 天；未来 DB 密码最长 90 天；泄露立即更换 |
| K2-AKSK | 对象存储、日志、KMS 等潜在云 AKSK | 优先工作负载身份/短期 STS；确需长期密钥则托管凭据服务 | 资源/动作/来源/环境四维最小策略；禁止主账号 | 短期凭证按小时；长期 AKSK 最长 90 天，提前 15 天告警；支持一键禁用 |
| K3-SVC | Flask Secret、LDAP Bind、SA/kubeconfig、证书私钥 | KMS/Vault + CSI/只读投射；文件 0400/0600 | 应用进程或指定 ServiceAccount；环境/用途隔离 | Flask Secret 180 天且双 key 迁移；LDAP 90 天；SA 短期；证书 90 天或企业基线 |
| K4-USER | 本地用户密码 | bcrypt 随机盐不可逆哈希 | 认证服务只能 verify；管理员不能读原文 | 泄露/重置立即更换；历史 5 次；特权账号状态每 90 天复核 |
| K5-API | MCP Token、模型 API Key、第三方 Token | MCP 摘要检索+过渡 AEAD；模型密文；主密钥来自 KMS/Vault | owner 与运行时最小读取；UI/DTO 不回显原文 | 默认 30 天、最长 90 天；新旧短时并行；疑似泄露立即撤销 |

KMS/Vault 不可用时禁止降级为明文环境变量、ConfigMap 或数据库明文。进程内可缓存已取得的 Secret 到其租约/配置的短有效期，最长不超过 15 分钟；续租失败后停止新建高敏操作，已有短任务在安全评估的 grace period 内结束。不得无限使用过期缓存。

### 8.3 MCP Token 迁移、轮换与回滚

目标 schema：`token_digest`、`token_ciphertext`、`key_version`、`token_prefix`、`rotated_from_id`、`revoked_at`、`expires_at`；旧 `token` 明文列最终移除。

- 检索：`HMAC-SHA256(pepper, token)` 固定长度摘要，pepper 存 KMS/Vault；比较使用常量时间。
- 过渡恢复：仅存量迁移需要可恢复时使用 AES-256-GCM 信封加密，AAD 绑定 token id、user id、scope type；新 Token 默认不提供再次查看。
- 顺序：加列 -> 新记录双写安全格式且停止生成 URL 配置 -> 批量摘要/密文回填 -> 双读对账 -> 关闭明文写 -> 清空明文列 -> 关闭 URL 路由 -> 删除明文列。
- 轮换：新 Token 创建后只显示一次；旧 Token 在经中间确认的兼容窗口内与新 Token 并行，之后自动撤销。兼容期禁止扩大 allowed tools/Scope。
- 回滚：只允许回滚代码读取路径和 key version；不恢复明文写入/明文列。批次前加密备份，记录行数、摘要和失败清单；回滚后仍不得在日志输出 Token。

### 8.4 模型 API Key 轮换

当前代码以 `fernet:v1:` 加密，密钥来自 `MODEL_CONFIG_ENCRYPTION_KEY` 或显式 `SECRET_KEY`，安全 DTO 不返回明文或密文字段。正式改造：

1. schema 增加 `key_version`；解密器按版本从 KMS/Vault 取得对应 KEK/Secret，支持 current + previous 多 key 解密。
2. 写入只使用 current key；后台按 owner 分批解密再加密，记录行数/hash 和失败项。
3. Fernet v1 保持只读兼容；新版本优先采用 AES-256-GCM 等支持显式 AAD 的 AEAD，AAD 绑定 config id、user id、provider。
4. 轮换完成并覆盖最长回滚窗口后禁用前一版本；密钥泄露时立即禁用配置、阻断模型调用、换 key 并全量重加密。

### 8.5 密钥使用红线

密钥不得进入源码、Git、镜像层、前端、URL、命令行参数、普通配置文件、日志、堆栈、Event、Evidence 或报告。禁止跨业务、跨环境共用 AKSK、pepper、Flask Secret 或 Token 加密 key。CI 必须执行 secret scanning；所有密钥元数据包含 owner、用途、环境、权限、创建/到期/轮换日期和应急联系人。
