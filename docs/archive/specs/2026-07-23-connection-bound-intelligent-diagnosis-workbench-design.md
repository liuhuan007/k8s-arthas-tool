# 连接池绑定的智能诊断工作台设计

## 1. 目标

将“智能诊断”收拢为连接池右侧工作区的一级标签，与监控、终端、文件和历史平级；删除左侧重复的“诊断中心”菜单，同时保留右上角全局诊断抽屉。

## 2. 核心边界

- `ConnectionStore.focusId` 是右侧工作区运行上下文的唯一入口。
- 智能诊断标签属于 `ConnectionWorkspace`，不得绕过当前焦点连接读取其他连接。
- 连接工作区始终使用 Pod `DiagnosisScope`；执行目标由当前 `runtime_target.connection_id` 精确锚定。
- 连接存在 `service_name` 时仅写入 `scope.metadata.service_name` 供画像和展示，不自动升级为 Service Scope，也不通过 Pod 名称猜测服务。
- 切换连接时重新挂载对应上下文；Pod Scope 相同但 `connection_id` 或容器不同的活动会话不得静默复用。
- Agent、Session、Plan、Evidence、Task Center 和报告链路继续复用现有实现。

## 3. 信息架构

连接工作区标签顺序：

```text
监控 | 智能诊断 | 采样/Arthas/热修复/性能诊断 | 终端 | 文件 | 历史
```

- “智能诊断”在 Pod 连接可用时展示，不强制要求 Arthas Ready。
- JVM 专属动作仍由能力级 SafetyGate 判断是否需要 Arthas。
- 无焦点连接时不展示右侧工作区，由现有空状态引导选择连接。

## 4. 上下文适配

连接上下文统一转换为：

```json
{
  "scope": {
    "scope_type": "pod",
    "cluster_name": "prod",
    "namespace": "orders",
    "pod_name": "orders-7d8f",
    "container_name": "app",
    "runtime_target": {
      "status": "resolved",
      "source": "connection_pool",
      "connection_id": "prod/orders/orders-7d8f",
      "pod_name": "orders-7d8f",
      "container_name": "app",
      "level": "pod"
    }
  }
}
```

连接记录明确包含 `service_name` 时仍保持 `scope_type=pod`，仅写入 `metadata.service_name`。服务级稳定 Scope 由未来服务选择入口负责，不在连接标签中猜测或自动升级。

## 5. 会话展示

- 会话列表默认收起，首页只突出当前问题、当前范围和诊断进度。
- 展开后使用紧凑列表，而不是大面积卡片网格。
- 当前连接切换导致范围变化时，现有控制器重置当前挂载状态，但不删除已持久化会话。
- 全局抽屉默认继承焦点连接；无焦点连接时维持通用新建诊断模式。

## 6. 入口收拢

- 删除 `static/index.html` 左侧 `data-side-group="diagnosis"` 菜单组。
- `openIntelligentDiagnosis()` 优先切换当前连接到 `agent` 标签；无焦点连接时打开全局抽屉。
- 旧 `/diagnosis-center` 页面和 API 暂时保留兼容，不再作为主导航入口。
- Demo 卡片和可见入口后续统一指向 `/?tab=agent` 或连接工作区切换函数。

## 7. 验收标准

- 选择不同连接时，智能诊断显示对应的 cluster/namespace/pod/connection_id。
- Pod 级连接无需 Arthas 即可进入智能诊断。
- 不存在 Service 元数据时不会猜测服务名。
- 左侧不再出现诊断中心及四个重复子菜单。
- 会话列表默认不展开，避免历史数据淹没主工作区。
- 右上角全局抽屉继续可用并继承焦点连接。
