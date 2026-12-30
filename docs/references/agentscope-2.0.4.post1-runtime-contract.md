# AgentScope 2.0.4.post1 Runtime Contract

## Locked Baseline

- Python requirement: `>=3.11`.
- Optional runtime pin: `agentscope==2.0.4.post1` in [`requirements-agentscope.txt`](../../requirements-agentscope.txt) only; it is not a base-platform dependency.
- Verified wheel SHA-256: `ec4fe650e0e666687bf44343cead524ac8a1b1d871061bb3bf06d148f463ecf8`.
- Machine verifier: [`tools/verify_agentscope_contract.py`](../../tools/verify_agentscope_contract.py). A successful run emits one JSON object with `status: "compatible"` and `version: "2.0.4.post1"`.

Run the contract checks with the active Python and explicit verified artifacts:

```powershell
$env:AGENTSCOPE_RUNTIME_DIR = '<path-to-verified-agentscope-target-runtime>'
$env:AGENTSCOPE_WHEEL_PATH = '<path-to-agentscope-2.0.4.post1-py3-none-any.whl>'
python tools/verify_agentscope_contract.py
python -m pytest tests/test_agentscope_runtime_contract.py -q
```

The verifier CLI uses the running interpreter's real `sys.version_info` as the unconditional Python gate and exposes no version-override argument. It fails closed before importing AgentScope for Python versions below 3.11. The optional `verify_contract(python_version=...)` parameter exists only as an in-process unit-test seam and is never passed by `main`. The verifier requires both explicit artifacts, verifies the wheel SHA-256, compares the wheel's AgentScope files to the target runtime, validates the runtime `RECORD`, and verifies imported module provenance. If optional artifacts are unavailable it returns JSON with `status: "not-installed"` and exit code `1`; real wheel, platform-specific pywin32, and SkillViewer tests skip rather than failing the base platform.

## Verified Public API

The verifier checks these public symbols:

| Module | Symbols |
| --- | --- |
| `agentscope.agent` | `Agent`, `ContextConfig`, `ModelConfig`, `ReActConfig` |
| `agentscope.model` | `ChatModelBase` |
| `agentscope.formatter` | `FormatterBase` |
| `agentscope.state` | `AgentState`, `TaskContext` |
| `agentscope.tool` | `Toolkit`, `ToolResponse`, `ToolBase` |
| `agentscope.skill` | `Skill`, `SkillLoaderBase`, `LocalSkillLoader` |
| `agentscope.mcp` | `MCPClient`, `StdioMCPConfig`, `HttpMCPConfig` |
| `agentscope.workspace` | `WorkspaceBase`, `LocalWorkspace` |
| `agentscope.event` | `AgentEvent`, `RequireUserConfirmEvent`, `RequireExternalExecutionEvent`, `ExternalExecutionResultEvent` |

It also verifies the exact constructor or method parameters:

- `Agent`: `name`, `system_prompt`, `model`, `toolkit`, `middlewares`, `state`, `offloader`, `model_config`, `context_config`, `react_config`.
- `Toolkit`: `tools`, `skills_or_loaders`, `mcps`, `tool_groups`, `skill_instruction_template`; `get_skill_instructions(activated_groups=...)`; and `call_tool(tool_call, state)`.
- `LocalSkillLoader`: `directory`, `scan_subdir`.
- `LocalWorkspace`: `workdir`, `workspace_id`, `default_mcps`, `skill_paths`, `instructions`.
- A `Toolkit` instance exposes `builtin_skill_viewer`.

On Windows, the verified target runtime provides `win32`, `win32/lib`, `pythonwin`, and `pywin32_system32`. The verifier never calls `site.addsitedir()` and never executes a `.pth` file. Only after wheel and runtime verification, it performs strict containment/existence checks, adds those known import directories manually, and calls `os.add_dll_directory()` for the verified `pywin32_system32` directory. The successful JSON report records the real `pywintypes` and `win32api` extension paths. A missing artifact or dependency remains a controlled fail-closed result.

## SkillViewer Boundary

`LocalSkillLoader` parses a standard `SKILL.md`, preserves its Markdown body in `Skill.markdown`, and does not execute a package script while loading. `Toolkit.builtin_skill_viewer` returns only the selected Skill's Markdown body. The runtime contract test creates a `scripts/` marker program and proves that viewing the Skill does not execute it.

`SkillViewer` is a read-only, non-MCP tool. It does not grant filesystem, shell, Kubernetes, Arthas, MCP, or task execution authority.

## 1.x Examples and Platform Authority

The `agentscope-ai/skills` examples are a knowledge-package repository, not the AgentScope 2.x Python runtime and not this project's Marketplace. Legacy 1.x names such as `agentscope.agent.ReActAgent`, `agentscope.memory.InMemoryMemory`, and `agentscope.pipeline.MsgHub` are not dependencies of this contract.

AgentScope remains bounded to sanitized context, declared capability proposals, read-only Skill viewing, and constrained diagnosis-role delegation. Production execution authority remains exclusively:

```text
CapabilityRegistry -> SafetyGate -> ActionExecutor -> Task Center -> task_logs.id（对外 run_id） -> Evidence
```

Neither `MCPClient`, `LocalWorkspace`, nor a Skill package bypasses that chain. The platform may inject verified local Skill directories through `LocalSkillLoader` and expose the built-in read-only SkillViewer, but live MCP integration, LocalWorkspace authority, P1 team runtime, and the P2 isolated worker remain future work.

## Current Single-Role Runtime Status

The verified P0 implementation is selected only by trusted `AGENT_ROLE_RUNTIME=agentscope` configuration. `AgentCoordinator` deterministically delegates one published diagnosis role through `DiagnosisRoleRuntimeAdapter`; the authoritative task identity is `AgentDelegationTask.id` and the result is `DiagnosisRoleResult`. It constructs `AgentScopeAgentFactory`, calls real `Agent.reply()`, uses `ModelGatewayChatModel` through `DefaultModelGatewayCompletionPort`, and creates `Toolkit(tools=[], skills_or_loaders=[LocalSkillLoader(...)], mcps=[], tool_groups=[])` only when the authoritative service profile, role declaration, user authorization, managed-root containment, and package digest checks all pass. The loader receives a temporary snapshot containing only `SKILL.md`; with no authorized binding, `skills_or_loaders=[]` remains the fail-closed default. Every task keeps `ReActConfig(max_iters=1)`.

Requests cannot select runtime, factory, driver, timeout, model configuration, or Skill filesystem paths. Explicit AgentScope execution fails closed without builtin fallback. SkillViewer remains read-only and does not enable live MCP, LocalWorkspace, multi-agent team APIs, isolated workers, or direct execution.
