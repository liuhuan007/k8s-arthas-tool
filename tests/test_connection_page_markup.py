import pytest
from pathlib import Path
from unittest.mock import patch
from server import app


@pytest.fixture
def client():
    app.config['TESTING'] = True
    with app.test_client() as client:
        yield client


@pytest.fixture
def authenticated_client(conformant_database):
    """创建一个已认证的测试客户端"""
    app.config['TESTING'] = True
    with app.test_client() as client:
        with client.session_transaction() as sess:
            sess['_user_id'] = '1'  # Flask-Login session key
        yield client


def test_index_page_has_connection_list_structure(authenticated_client):
    """Test that index.html has connection list structure"""
    with patch('server.current_user') as mock_user:
        mock_user.is_authenticated = True
        response = authenticated_client.get('/', buffered=True)
        assert response.status_code == 200
        html = response.data.decode()
        assert 'connection-list-container' in html
        assert 'connection-table' in html


def test_page_shell_component_exists(authenticated_client):
    """Test that page-shell.js is loaded"""
    with patch('server.current_user') as mock_user:
        mock_user.is_authenticated = True
        response = authenticated_client.get('/', buffered=True)
        assert response.status_code == 200
        html = response.data.decode()
        assert 'page-shell.js' in html


def test_connection_page_context_component_exists(authenticated_client):
    """Test that connection-page-context.js is loaded"""
    with patch('server.current_user') as mock_user:
        mock_user.is_authenticated = True
        response = authenticated_client.get('/connection-detail', buffered=True)
        assert response.status_code == 200
        html = response.data.decode()
        assert 'connection-page-context.js' in html


def test_connection_detail_page_exists(authenticated_client):
    """Test that connection-detail.html exists"""
    with patch('server.current_user') as mock_user:
        mock_user.is_authenticated = True
        response = authenticated_client.get('/connection-detail', buffered=True)
        assert response.status_code == 200
        html = response.data.decode()
        assert 'connection-detail-container' in html


def test_two_step_connection_dom_target(authenticated_client):
    """Test that two-step-connection.js has configurable DOM target"""
    with patch('server.current_user') as mock_user:
        mock_user.is_authenticated = True
        response = authenticated_client.get('/connection-detail', buffered=True)
        assert response.status_code == 200
        html = response.data.decode()
        assert 'two-step-connection.js' in html


def test_workspace_pages_exist(authenticated_client):
    """Test that all workspace pages exist"""
    with patch('server.current_user') as mock_user:
        mock_user.is_authenticated = True
        pages = ['/terminal', '/monitor', '/filebrowser', '/diagnose', '/arthas-console', '/profiler', '/history']
        for page in pages:
            response = authenticated_client.get(page, buffered=True)
            assert response.status_code == 200


def test_ai_entry_is_floating_ball():
    """智能诊断入口已重构为悬浮球(FAB)，由 page-shell.js 注入，旧右上角入口已移除"""
    root = Path(__file__).resolve().parent.parent
    shell = (root / "static/js/components/page-shell.js").read_text(encoding="utf-8")
    styles = (root / "static/css/components/diagnosis.css").read_text(encoding="utf-8")
    assert "diagnosis-agent-fab" in shell
    assert "diagnosis-agent-drawer" in shell
    assert "diagnosis-agent-top-entry" not in shell
    assert "diagnosis-agent-fab" in styles
    assert "diagnosis-agent-drawer" in styles


def test_status_bar_is_lightweight(authenticated_client):
    """Test that status bar is lightweight"""
    with patch('server.current_user') as mock_user:
        mock_user.is_authenticated = True
        response = authenticated_client.get('/', buffered=True)
        assert response.status_code == 200
        html = response.data.decode()
        assert 'conn-status-bar' in html
        assert '查看详情' in html