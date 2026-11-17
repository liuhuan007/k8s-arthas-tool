from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import importlib.metadata
import json
from pathlib import Path
import shutil
import tempfile
from typing import Any

from backend.agent.diagnosis_role_runtime_adapter import DiagnosisRoleRuntimeUnavailableError
from backend.agent.model_gateway_completion_port import (
    DefaultModelGatewayCompletionPort,
)


EXPECTED_AGENTSCOPE_VERSION = "2.0.4.post1"


@dataclass(frozen=True)
class _AgentScopeRuntime:
    Agent: type
    AgentState: type
    ContextConfig: type
    LocalSkillLoader: type
    ModelConfig: type
    ReActConfig: type
    TextBlock: type
    Toolkit: type
    UserMsg: type


def _load_agentscope_runtime():
    try:
        actual_version = importlib.metadata.version("agentscope")
    except importlib.metadata.PackageNotFoundError as exc:
        raise DiagnosisRoleRuntimeUnavailableError("AgentScope 2.x is not installed") from exc
    if actual_version != EXPECTED_AGENTSCOPE_VERSION:
        raise DiagnosisRoleRuntimeUnavailableError(
            f"AgentScope {EXPECTED_AGENTSCOPE_VERSION} is required"
        )
    try:
        from agentscope.agent import Agent, ContextConfig, ModelConfig, ReActConfig
        from agentscope.message import TextBlock, UserMsg
        from agentscope.skill import LocalSkillLoader
        from agentscope.state import AgentState
        from agentscope.tool import Toolkit
    except (ImportError, ModuleNotFoundError) as exc:
        raise DiagnosisRoleRuntimeUnavailableError("AgentScope 2.x is not installed") from exc
    return _AgentScopeRuntime(
        Agent=Agent,
        AgentState=AgentState,
        ContextConfig=ContextConfig,
        LocalSkillLoader=LocalSkillLoader,
        ModelConfig=ModelConfig,
        ReActConfig=ReActConfig,
        TextBlock=TextBlock,
        Toolkit=Toolkit,
        UserMsg=UserMsg,
    )


@dataclass(frozen=True)
class AgentScopeAgentSession:
    agent: Any
    user_message_type: type
    text_block_type: type
    skill_snapshot_paths: tuple[str, ...] = field(default_factory=tuple)

    async def reply_text(self, payload: dict, timeout_seconds: int) -> str:
        message = self.user_message_type(
            name="platform",
            content=json.dumps(payload, ensure_ascii=False, sort_keys=True),
        )
        reply = await _reply_before_deadline(
            self.agent,
            message,
            float(timeout_seconds),
        )
        blocks = list(reply.get_content_blocks())
        if not blocks or any(
            not isinstance(block, self.text_block_type) for block in blocks
        ):
            raise ValueError("AgentScope reply must contain text blocks only")
        text = reply.get_text_content()
        if not isinstance(text, str) or not text.strip():
            raise ValueError("AgentScope reply text is empty")
        return text.strip()

    def close(self) -> None:
        for path in self.skill_snapshot_paths:
            shutil.rmtree(path, ignore_errors=True)

    def __del__(self):
        self.close()


async def _reply_before_deadline(agent, message, timeout_seconds: float):
    loop = asyncio.get_running_loop()
    reply_task = asyncio.create_task(agent.reply(message))
    deadline = loop.create_future()

    def expire_deadline():
        if not deadline.done():
            deadline.set_result(None)

    timeout_handle = loop.call_later(timeout_seconds, expire_deadline)
    try:
        completed, _ = await asyncio.wait(
            (reply_task, deadline),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if deadline in completed:
            reply_task.cancel()
            await asyncio.gather(reply_task, return_exceptions=True)
            raise asyncio.TimeoutError()
        return reply_task.result()
    except asyncio.CancelledError:
        reply_task.cancel()
        await asyncio.gather(reply_task, return_exceptions=True)
        raise
    finally:
        timeout_handle.cancel()
        if not deadline.done():
            deadline.cancel()


class AgentScopeAgentFactory:
    def __init__(self, completion_port=None):
        self._completion_port = completion_port or DefaultModelGatewayCompletionPort()

    def create_session(
        self,
        *,
        role,
        system_prompt,
        user_id,
        config_id,
        session_id,
        output_schema,
        skill_directories=(),
        skill_digests=None,
        skill_root=None,
    ):
        runtime = _load_agentscope_runtime()
        from backend.agent.agentscope_chat_model import ModelGatewayChatModel

        model = ModelGatewayChatModel(
            completion_port=self._completion_port,
            user_id=user_id,
            config_id=config_id,
            response_schema=output_schema,
            metadata={
                "purpose": "diagnosis-role-analysis",
                "role_key": role.role_key,
                "role_version": role.version,
            },
        )
        skill_loaders = []
        skill_snapshot_paths = []
        if skill_directories and skill_root is None:
            raise ValueError("AgentScope Skill root is required")
        digest_map = dict(skill_digests or {})
        for directory in skill_directories or ():
            from services.skill_registry import SkillRegistry

            path = Path(directory)
            expected_digest = digest_map.get(str(path))
            if not expected_digest:
                raise ValueError("AgentScope Skill digest is required")
            _, assets = SkillRegistry.load_verified_package_assets(
                path,
                managed_root=skill_root,
                expected_digest=expected_digest,
            )
            asset_map = dict(assets)
            if "SKILL.md" not in asset_map:
                raise ValueError("AgentScope Skill entrypoint is missing")
            snapshot = Path(tempfile.mkdtemp(prefix="agentscope-skill-"))
            try:
                (snapshot / "SKILL.md").write_bytes(asset_map["SKILL.md"])
            except Exception:
                shutil.rmtree(snapshot, ignore_errors=True)
                raise
            skill_snapshot_paths.append(str(snapshot))
            skill_loaders.append(
                runtime.LocalSkillLoader(directory=str(snapshot), scan_subdir=False)
            )
        try:
            toolkit = runtime.Toolkit(
                tools=[],
                skills_or_loaders=skill_loaders,
                mcps=[],
                tool_groups=[],
            )
            agent = runtime.Agent(
                name=role.role_key,
                system_prompt=system_prompt,
                model=model,
                toolkit=toolkit,
                state=runtime.AgentState(session_id=session_id),
                model_config=runtime.ModelConfig(max_retries=0),
                context_config=runtime.ContextConfig(),
                react_config=runtime.ReActConfig(
                    max_iters=1,
                    interruption_raise_cancelled_error=True,
                ),
            )
        except Exception:
            for snapshot_path in skill_snapshot_paths:
                shutil.rmtree(snapshot_path, ignore_errors=True)
            raise
        return AgentScopeAgentSession(
            agent,
            runtime.UserMsg,
            runtime.TextBlock,
            tuple(skill_snapshot_paths),
        )
