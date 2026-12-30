# 可维护性与变更检查

修改前确定哪一层拥有这条规则。页面展示服务端判断，接口组合业务逻辑，执行层负责与目标交互。相同的权限、证据门槛和目标判定只维护一个实现。

## 1. 改动放在哪里

| 变更 | 复用入口 | 必查反例 |
|---|---|---|
| 集群与命名空间授权 | [授权服务](../../services/authorization_service.py) | 权限撤销、跨账户、同名资源 |
| Pod 监控与日志 | [目标解析](../../services/monitor_target.py) · [监控采集](../../backend/pod_monitor.py) | 同名重建、容器重启、并发订阅、迟到响应 |
| JVM 采集 | [采样服务](../../services/profiler_service.py) · [恢复模块](../../services/profiler_recovery.py) | 双击、取消、服务重启、远端状态不明 |
| 工件交付 | [访问控制](../../services/profiler_access.py) · [工件校验](../../services/profiler_artifacts.py) | 路径替换、摘要变化、下载期间撤权 |
| 分析与报告 | [CPU 证据解析](../../services/evidence_parsers/cpu_profile.py) · [报告撰写](../../services/agent_harness/report_writer.py) | 样本不足、解析失败、相反信号、证据缺失 |
| 页面状态 | [连接状态](../../static/js/core/connection-store.js) · [API 封装](../../static/js/core/api.js) | 切换连接、重复订阅、网络中断 |
| 数据结构 | [模型定义](../../models/schema.py) · [数据库入口](../../models/db.py) | 空库初始化、结构漂移、非空库误写 |

## 2. 编码与故障处理

- Python 模块和函数采用 `snake_case`，类采用 `PascalCase`。公共接口明确输入、返回值及失败条件。保持调用方兼容时给新参数提供安全默认值。
- 原生 JavaScript 沿用组件边界。服务返回的日志、文件名和错误文本按纯文本或转义后渲染。脚本变更同步检查静态入口版本。
- 外部调用设置超时并区分拒绝、不可达、空结果和数据损坏。只读查询可以有界重试。改变目标状态的动作先查原执行记录。
- 锁内只维护共享状态。网络、磁盘和用户确认等待放在锁外。停止和释放时核对当前所有者，防止旧工作线程清掉新的占用。
- 日志记录阶段、运行编号、错误类别和耗时。禁止输出凭据、完整环境变量和未脱敏工件。高风险动作另记审计，见[安全设计](09-security-audit.md)。

## 3. 验证顺序

从仓库根目录运行与本次改动相关的检查。先写可复现问题的用例，再修复并复跑。以下命令不挂载远端 JVM。

```powershell
python tools/check_python_runtime.py
python tools/lint_baseline.py --baseline config/lint-baseline.json
python -m pytest -q tests/test_docs_architecture_contract.py tests/test_python_runtime_baseline.py
python tools/check_docs_integrity.py --root docs
git diff --check
```

涉及交互时运行[浏览器回归](../../e2e-test/interaction-regression.js)，涉及采集或工件时按[执行验收](../references/diagnostic-execution-checks.md)扩展范围。区分本地模拟、真实服务和真实集群的结论。不要用更新基线掩盖新增问题。

## 4. 发布和回退

提交说明包含用户可见变化、验证范围和剩余风险。版本、数据库与部署边界以[发布手册](../release/release-runbook.md)为准。保留可运行版本、对应静态资源、配置和受控备份。回退前停止新增高风险动作，核对在途任务，恢复后检查登录、权限、历史工件和探针。不要在兼容性未核实时覆盖已有数据库。
