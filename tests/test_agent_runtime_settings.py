import pytest

from services.agent_harness.agent_runtime_settings import AgentRuntimeSettings
from services.agent_harness.agent_coordinator_factory import build_agent_coordinator


class _Factory:
    pass


def test_runtime_settings_default_to_builtin():
    settings = AgentRuntimeSettings.from_env({})
    assert settings.runtime_name == "builtin"
    assert settings.timeout_seconds == 90
    assert settings.model_config_id is None


def test_runtime_settings_accept_trusted_agentscope_values():
    settings = AgentRuntimeSettings.from_env({
        "AGENT_ROLE_RUNTIME": "agentscope",
        "AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS": "120",
        "AGENTSCOPE_MODEL_CONFIG_ID": "7",
    })
    assert settings.runtime_name == "agentscope"
    assert settings.timeout_seconds == 120
    assert settings.model_config_id == 7


@pytest.mark.parametrize("value", ["10", "300"])
def test_runtime_settings_accept_timeout_boundaries(value):
    settings = AgentRuntimeSettings.from_env({
        "AGENT_ROLE_RUNTIME": "agentscope",
        "AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS": value,
    })
    assert settings.timeout_seconds == int(value)


@pytest.mark.parametrize("value", ["", "experimental", "reactagent", "worker"])
def test_runtime_settings_reject_unknown_runtime(value):
    with pytest.raises(ValueError, match="Unsupported diagnosis role runtime"):
        AgentRuntimeSettings.from_env({"AGENT_ROLE_RUNTIME": value})


@pytest.mark.parametrize("value", ["9", "301", "not-a-number"])
def test_runtime_settings_reject_invalid_timeout(value):
    with pytest.raises(ValueError, match="timeout"):
        AgentRuntimeSettings.from_env({
            "AGENT_ROLE_RUNTIME": "agentscope",
            "AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS": value,
        })


@pytest.mark.parametrize("value", ["0", "-1", "not-a-number"])
def test_runtime_settings_reject_invalid_model_config_id(value):
    with pytest.raises(ValueError, match="model config id"):
        AgentRuntimeSettings.from_env({
            "AGENT_ROLE_RUNTIME": "agentscope",
            "AGENTSCOPE_MODEL_CONFIG_ID": value,
        })


def test_coordinator_factory_keeps_builtin_default(monkeypatch):
    captured = {}
    monkeypatch.setattr(
        "services.agent_harness.agent_coordinator_factory.AgentCoordinator",
        lambda **kwargs: captured.update(kwargs) or kwargs,
    )
    coordinator = build_agent_coordinator(settings=AgentRuntimeSettings())
    assert coordinator["runtime_name"] == "builtin"
    assert captured["agentscope_agent_factory"] is None


def test_coordinator_factory_constructs_real_builtin_coordinator():
    coordinator = build_agent_coordinator(settings=AgentRuntimeSettings())
    assert coordinator._runtime_adapter.__class__.__name__ == "BuiltinDiagnosisRoleRuntimeAdapter"


def test_coordinator_factory_passes_only_trusted_agentscope_factory(monkeypatch):
    monkeypatch.setattr(
        "services.agent_harness.agent_coordinator_factory.AgentCoordinator",
        lambda **kwargs: kwargs,
    )
    factory = _Factory()
    coordinator = build_agent_coordinator(
        settings=AgentRuntimeSettings.from_env({
            "AGENT_ROLE_RUNTIME": "agentscope",
            "AGENTSCOPE_ANALYSIS_TIMEOUT_SECONDS": "120",
            "AGENTSCOPE_MODEL_CONFIG_ID": "7",
        }),
        agentscope_agent_factory=factory,
    )
    assert coordinator["runtime_name"] == "agentscope"
    assert coordinator["agentscope_agent_factory"] is factory
    assert coordinator["agentscope_timeout_seconds"] == 120
    assert coordinator["agentscope_model_config_id"] == 7


def test_coordinator_factory_lazily_constructs_agentscope_factory(monkeypatch):
    monkeypatch.setattr(
        "services.agent_harness.agent_coordinator_factory.AgentCoordinator",
        lambda **kwargs: kwargs,
    )

    coordinator = build_agent_coordinator(
        settings=AgentRuntimeSettings("agentscope", 90, None),
    )

    assert coordinator["agentscope_agent_factory"].__class__.__name__ == "AgentScopeAgentFactory"
