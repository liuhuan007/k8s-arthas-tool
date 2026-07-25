from types import SimpleNamespace

import pytest
from flask import Flask
from flask_login import LoginManager, UserMixin

from api.model_gateway import init_model_gateway, model_gateway_bp
from backend.config import Config
from models import db as db_module
from models.db import Database
from services.model_gateway.config_repository import ConfigRepository
from services.model_gateway.contracts import ModelResponse, ModelStreamEvent
from services.model_gateway.gateway import ModelGateway
from services.model_gateway.provider_registry import ProviderRegistry
from services.model_gateway.usage_tracker import UsageTracker


@pytest.fixture
def fresh_db(tmp_path, monkeypatch):
    monkeypatch.setenv("MODEL_CONFIG_ENCRYPTION_KEY", "task-4-api-test-encryption-key")
    monkeypatch.setenv("MODEL_GATEWAY_ALLOWED_HOSTS", "models.example")
    original_db_file = Config.DB_FILE
    Config.DB_FILE = str(tmp_path / "model-gateway-api.db")
    Database._instance = None
    db_module._db_instance = None
    database = Database()
    database.initialize()
    yield database
    Database._instance = None
    db_module._db_instance = None
    Config.DB_FILE = original_db_file


class ApiProvider:
    key = "openai-compatible"

    def complete(self, config, request):
        return ModelResponse(
            content="ok",
            provider_key=self.key,
            model_name=config["model_name"],
            finish_reason="stop",
        )

    def stream(self, config, request):
        yield ModelStreamEvent("start")
        yield ModelStreamEvent("delta", delta="ok")
        yield ModelStreamEvent("done", finish_reason="stop")

    def test_connection(self, config):
        return {
            "ok": True,
            "provider_key": self.key,
            "model_name": config["model_name"],
            "has_runtime_key": bool(config.get("api_key")),
        }


class AuthUser(UserMixin):
    def __init__(self, user_id):
        self.id = user_id


@pytest.fixture
def api_client(fresh_db):
    user_one = fresh_db.fetch_one("SELECT id FROM users ORDER BY id LIMIT 1")["id"]
    user_two = fresh_db.insert("users", {
        "username": "isolated-user",
        "password_hash": "hash",
        "role": "user",
        "status": "active",
    })
    users = {str(user_one): AuthUser(user_one), str(user_two): AuthUser(user_two)}

    app = Flask(__name__)
    app.secret_key = "task-4-api-session"
    login_manager = LoginManager(app)

    @login_manager.user_loader
    def load_user(user_id):
        return users.get(str(user_id))

    app.register_blueprint(model_gateway_bp)
    repository = ConfigRepository(fresh_db)
    registry = ProviderRegistry()
    registry.register(ApiProvider(), aliases=("openai", "deepseek", "qwen", "newapi"))
    gateway = ModelGateway(repository, registry, usage_tracker=UsageTracker())
    init_model_gateway(repository=repository, gateway=gateway, registry=registry)

    client = app.test_client()

    def login(user_id):
        with client.session_transaction() as session:
            session["_user_id"] = str(user_id)
            session["_fresh"] = True

    return SimpleNamespace(
        client=client,
        login=login,
        user_one=user_one,
        user_two=user_two,
        database=fresh_db,
    )


def create_config(client, name="primary", default=True):
    return client.post("/api/models/configs", json={
        "config_name": name,
        "provider_key": "openai",
        "base_url": "https://models.example/v1/",
        "model_name": "model-a",
        "api_key": f"{name}-secret",
        "options": {"temperature": 0.2},
        "is_default": default,
    })


def test_model_api_requires_authentication(api_client):
    response = api_client.client.get("/api/models/providers")
    assert response.status_code == 401


def test_model_api_crud_default_uniqueness_and_safe_dtos(api_client):
    api_client.login(api_client.user_one)

    providers = api_client.client.get("/api/models/providers")
    assert providers.status_code == 200
    provider_payload = providers.get_json()["providers"]
    assert provider_payload[0]["key"] == "openai-compatible"
    assert provider_payload[0]["capabilities"] == {
        "streaming": True,
        "structured_output": True,
    }
    assert "tools" not in str(provider_payload).lower()

    first = create_config(api_client.client, "primary", default=True)
    assert first.status_code == 201
    first_config = first.get_json()["config"]
    assert first_config["has_api_key"] is True
    assert "api_key" not in first_config
    assert "api_key_ciphertext" not in first_config

    second = create_config(api_client.client, "secondary", default=True)
    assert second.status_code == 201
    second_config = second.get_json()["config"]

    listed = api_client.client.get("/api/models/configs")
    assert listed.status_code == 200
    configs = listed.get_json()["configs"]
    assert [item["config_name"] for item in configs] == ["primary", "secondary"]
    assert [item["is_default"] for item in configs] == [False, True]
    assert all("api_key" not in item and "api_key_ciphertext" not in item for item in configs)

    updated = api_client.client.put(
        f"/api/models/configs/{first_config['id']}",
        json={"model_name": "model-b", "is_default": True},
    )
    assert updated.status_code == 200
    assert updated.get_json()["config"]["model_name"] == "model-b"

    rows = api_client.database.fetch_all(
        "SELECT id, is_default FROM model_configs WHERE user_id = ? ORDER BY id",
        (api_client.user_one,),
    )
    assert rows == [
        {"id": first_config["id"], "is_default": 1},
        {"id": second_config["id"], "is_default": 0},
    ]

    tested = api_client.client.post(f"/api/models/configs/{first_config['id']}/test")
    assert tested.status_code == 200
    assert tested.get_json()["result"] == {
        "ok": True,
        "provider_key": "openai-compatible",
        "model_name": "model-b",
        "has_runtime_key": True,
    }

    deleted = api_client.client.delete(f"/api/models/configs/{second_config['id']}")
    assert deleted.status_code == 200
    assert deleted.get_json() == {"ok": True}


@pytest.mark.parametrize("forbidden_field", [
    "system_prompt",
    "tools",
    "agent_id",
    "session_id",
    "execution_mode",
])
def test_model_api_rejects_agent_and_execution_fields(api_client, forbidden_field):
    api_client.login(api_client.user_one)
    payload = {
        "config_name": "unsafe",
        "provider_key": "openai",
        "base_url": "https://models.example/v1",
        "model_name": "model-a",
        forbidden_field: {} if forbidden_field == "tools" else "forbidden",
    }

    response = api_client.client.post("/api/models/configs", json=payload)

    assert response.status_code == 400
    assert forbidden_field in response.get_json()["forbidden_fields"]
    assert api_client.database.fetch_one(
        "SELECT id FROM model_configs WHERE config_name = 'unsafe'"
    ) is None


def test_model_api_enforces_user_isolation_for_list_update_delete_and_test(api_client):
    api_client.login(api_client.user_one)
    created = create_config(api_client.client).get_json()["config"]

    api_client.login(api_client.user_two)
    assert api_client.client.get("/api/models/configs").get_json() == {"configs": []}
    assert api_client.client.put(
        f"/api/models/configs/{created['id']}", json={"model_name": "stolen"}
    ).status_code == 404
    assert api_client.client.delete(
        f"/api/models/configs/{created['id']}"
    ).status_code == 404
    assert api_client.client.post(
        f"/api/models/configs/{created['id']}/test"
    ).status_code == 404

    stored = api_client.database.fetch_one(
        "SELECT model_name FROM model_configs WHERE id = ?", (created["id"],)
    )
    assert stored["model_name"] == "model-a"


@pytest.mark.parametrize("options", [
    {"api_key": "plaintext-secret"},
    {"extra_body": {"tools": [{"type": "function"}]}},
    {"metadata": {"agent_id": "agent-1"}},
    {"stop": ["safe", {"evidence": "hidden"}]},
])
def test_model_api_rejects_nested_secret_tool_and_agent_options(api_client, options):
    api_client.login(api_client.user_one)

    response = api_client.client.post("/api/models/configs", json={
        "config_name": "nested-unsafe",
        "provider_key": "openai",
        "base_url": "https://models.example/v1",
        "model_name": "model-a",
        "options": options,
    })

    assert response.status_code == 400
    assert api_client.database.fetch_one(
        "SELECT id FROM model_configs WHERE config_name = 'nested-unsafe'"
    ) is None
