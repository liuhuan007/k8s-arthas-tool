import pathlib
import sqlite3

ROOT = pathlib.Path(__file__).resolve().parents[1]
USERS = (ROOT / 'api' / 'users.py').read_text(encoding='utf-8')
CLUSTERS = (ROOT / 'api' / 'clusters.py').read_text(encoding='utf-8')
POD_APIS = (ROOT / 'api' / 'pod_apis.py').read_text(encoding='utf-8')
TASK_CENTER = (ROOT / 'api' / 'task_center.py').read_text(encoding='utf-8')
SERVER = (ROOT / 'server.py').read_text(encoding='utf-8')
USER_MANAGEMENT_HTML = (ROOT / 'static' / 'user-management.html').read_text(encoding='utf-8')
USER_MANAGEMENT_JS = (ROOT / 'static' / 'js' / 'user-management.js').read_text(encoding='utf-8')
AUTHZ_PATH = ROOT / 'services' / 'authorization_service.py'


def test_user_namespace_permissions_table_exists():
    from models.schema import SCHEMA_STATEMENTS

    connection = sqlite3.connect(":memory:")
    try:
        for statement in SCHEMA_STATEMENTS:
            connection.execute(statement)

        columns = {row[1]: row for row in connection.execute("PRAGMA table_info(user_namespaces)")}
        expected_types = {"user_id": "INTEGER", "cluster_id": "TEXT", "namespace": "TEXT"}
        for name, expected_type in expected_types.items():
            assert name in columns
            assert columns[name][2] == expected_type
            assert columns[name][3] == 1

        unique_columns = []
        for index in connection.execute("PRAGMA index_list(user_namespaces)"):
            if index[2]:
                names = [row[2] for row in connection.execute(f"PRAGMA index_info({index[1]})")]
                if set(names) == {"user_id", "cluster_id", "namespace"}:
                    unique_columns = names
        assert unique_columns
    finally:
        connection.close()


def test_user_namespace_api_routes_exist():
    assert "/user-namespaces/<int:user_id>" in USERS
    assert "/user-namespaces" in USERS
    assert "assign_namespace" in USERS
    assert "remove_namespace" in USERS
    assert "remove_namespace_by_user_cluster_namespace" in USERS


def test_authorization_service_contract_exists():
    source = AUTHZ_PATH.read_text(encoding='utf-8')
    assert 'class AuthorizationService' in source
    assert 'can_access_cluster' in source
    assert 'can_access_namespace' in source
    assert 'filter_namespaces' in source
    assert 'require_namespace_access' in source


def test_namespace_authorization_is_integrated_with_cluster_and_pod_entrypoints():
    assert 'AuthorizationService.filter_namespaces' in CLUSTERS
    assert 'AuthorizationService.can_access_namespace' in CLUSTERS
    assert 'AuthorizationService.require_namespace_access' in POD_APIS
    assert 'AuthorizationService.require_namespace_access' in TASK_CENTER
    assert 'AuthorizationService.require_namespace_access' in SERVER


def test_namespace_permission_error_message_is_consistent():
    combined = '\n'.join([CLUSTERS, POD_APIS, TASK_CENTER, SERVER])
    assert '无权访问该 namespace' in combined


def test_admin_namespace_listing_is_not_filtered_by_user_namespace_grants():
    source = AUTHZ_PATH.read_text(encoding='utf-8')
    assert 'if AuthorizationService._is_admin(user):\n            return ns_list' in source


def test_namespace_authorization_uses_visible_namespace_select():
    assert 'id="namespaceSelect"' in USER_MANAGEMENT_HTML
    assert 'const namespaceSelect = document.getElementById(\'namespaceSelect\');' in USER_MANAGEMENT_JS
    assert 'namespaceSelect.innerHTML = namespaces.map' in USER_MANAGEMENT_JS
