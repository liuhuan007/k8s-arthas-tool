from services.agent_harness.agent_coordinator import AgentCoordinator
from services.agent_harness.agent_runtime_settings import AgentRuntimeSettings


def build_agent_coordinator(
    *,
    role_registry=None,
    session_store=None,
    database=None,
    settings=None,
    agentscope_agent_factory=None,
    model_gateway=None,
):
    selected = settings or AgentRuntimeSettings.from_env()
    if selected.runtime_name == "agentscope" and agentscope_agent_factory is None:
        from backend.agent.agentscope_agent_factory import AgentScopeAgentFactory

        agentscope_agent_factory = AgentScopeAgentFactory()
    resolved_gateway = model_gateway
    if selected.runtime_name == "builtin" and resolved_gateway is None:
        try:
            from services.model_gateway import get_model_gateway

            resolved_gateway = get_model_gateway()
        except Exception:
            resolved_gateway = None
    return AgentCoordinator(
        role_registry=role_registry,
        session_store=session_store,
        database=database,
        model_gateway=resolved_gateway,
        runtime_name=selected.runtime_name,
        agentscope_agent_factory=agentscope_agent_factory,
        agentscope_timeout_seconds=selected.timeout_seconds,
        agentscope_model_config_id=selected.model_config_id,
    )
