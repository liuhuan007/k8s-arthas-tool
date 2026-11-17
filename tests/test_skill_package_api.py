from io import BytesIO
from types import SimpleNamespace
import zipfile

from flask import Flask

import api.skills as skills_api


def _zip_payload():
    stream = BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr(
            "SKILL.md",
            "---\nname: api-skill\ndescription: API imported skill\n---\n# API Skill\n",
        )
        archive.writestr("references/guide.md", "guide")
    stream.seek(0)
    return stream


def _response(result):
    if isinstance(result, tuple):
        return result[0].get_json(), result[1]
    return result.get_json(), result.status_code


def test_import_endpoint_routes_zip_to_complete_package_import(monkeypatch):
    calls = []

    class _Registry:
        def import_package_zip(self, path, created_by):
            calls.append((path, created_by))
            assert path.exists()
            assert path.suffix == ".zip"
            return 41

    monkeypatch.setattr(skills_api, "get_skill_registry", lambda: _Registry())
    monkeypatch.setattr(skills_api, "current_user", SimpleNamespace(id=7, is_admin=False))
    app = Flask(__name__)
    with app.test_request_context(
        "/api/skills/registry/import",
        method="POST",
        data={"file": (_zip_payload(), "skill.zip")},
        content_type="multipart/form-data",
    ):
        payload, status = _response(skills_api.import_skill.__wrapped__())

    assert status == 201
    assert payload["skill_id"] == 41
    assert calls[0][1] == 7
    assert not calls[0][0].exists()


def test_viewer_endpoint_returns_readonly_markdown_for_owner(monkeypatch):
    class _Registry:
        def view_skill(self, skill_id, *, user_id, is_admin):
            assert (skill_id, user_id, is_admin) == (12, 7, False)
            return {
                "id": 12,
                "name": "thread-analysis",
                "version": "1.0.0",
                "description": "Thread analysis",
                "markdown": "# Thread Analysis",
            }

    monkeypatch.setattr(skills_api, "get_skill_registry", lambda: _Registry())
    monkeypatch.setattr(skills_api, "current_user", SimpleNamespace(id=7, is_admin=False))
    app = Flask(__name__)
    with app.test_request_context("/api/skills/registry/12/viewer"):
        payload, status = _response(skills_api.view_skill_markdown.__wrapped__(12))

    assert status == 200
    assert payload["skill"]["markdown"] == "# Thread Analysis"
    assert "package_path" not in payload["skill"]


def test_viewer_endpoint_returns_403_for_non_owner(monkeypatch):
    class _Registry:
        def view_skill(self, skill_id, *, user_id, is_admin):
            raise PermissionError("Skill viewer access denied")

    monkeypatch.setattr(skills_api, "get_skill_registry", lambda: _Registry())
    monkeypatch.setattr(skills_api, "current_user", SimpleNamespace(id=8, is_admin=False))
    app = Flask(__name__)
    with app.test_request_context("/api/skills/registry/12/viewer"):
        payload, status = _response(skills_api.view_skill_markdown.__wrapped__(12))

    assert status == 403
    assert payload["ok"] is False


def test_import_endpoint_rejects_oversized_upload_before_registry(monkeypatch):
    class _Registry:
        def import_package_zip(self, path, created_by):
            raise AssertionError("oversized upload must not reach registry")

    monkeypatch.setattr(skills_api, "get_skill_registry", lambda: _Registry())
    monkeypatch.setattr(skills_api, "current_user", SimpleNamespace(id=7, is_admin=False))
    monkeypatch.setattr(skills_api, "MAX_SKILL_UPLOAD_BYTES", 8)
    app = Flask(__name__)
    with app.test_request_context(
        "/api/skills/registry/import",
        method="POST",
        data={"file": (BytesIO(b"0123456789"), "skill.zip")},
        content_type="multipart/form-data",
    ):
        payload, status = _response(skills_api.import_skill.__wrapped__())

    assert status == 400
    assert payload["error"] == "Skill upload is too large"


def test_update_endpoint_passes_owner_authorization_and_returns_403(monkeypatch):
    class _Registry:
        def update_skill(self, skill_id, updates, *, user_id, is_admin):
            assert (skill_id, updates, user_id, is_admin) == (
                12,
                {"description": "changed"},
                8,
                False,
            )
            raise PermissionError("Skill management access denied")

    monkeypatch.setattr(skills_api, "get_skill_registry", lambda: _Registry())
    monkeypatch.setattr(skills_api, "current_user", SimpleNamespace(id=8, is_admin=False, role="user"))
    app = Flask(__name__)
    with app.test_request_context(
        "/api/skills/registry/12",
        method="PUT",
        json={"description": "changed"},
    ):
        payload, status = _response(skills_api.update_skill.__wrapped__(12))

    assert status == 403
    assert payload["ok"] is False
