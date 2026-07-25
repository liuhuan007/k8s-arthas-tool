from pathlib import Path
from types import SimpleNamespace

from flask import Flask

from api import agent as agent_module
from api import agent_framework
from api import ai_chat
from tools.check_docs_integrity import main, scan_docs


ROOT = Path(__file__).resolve().parents[1]


def test_ai_chat_is_an_explicit_gone_endpoint():
    app = Flask(__name__)

    with app.test_request_context('/api/ai/chat', method='POST', json={'messages': []}):
        response = ai_chat.ai_chat.__wrapped__()

    assert response.status_code == 410
    assert response.get_json()['error'] == 'endpoint_gone'


def test_agent_framework_chat_is_an_explicit_gone_endpoint():
    app = Flask(__name__)

    with app.test_request_context(
        '/api/agent-fw/chat',
        method='POST',
        json={'message': 'inspect CPU'},
    ):
        response = agent_framework.agent_chat.__wrapped__()

    assert response.status_code == 410
    assert response.get_json() == {
        'deprecated': True,
        'error': 'endpoint_gone',
        'replacement': '/api/agent/*',
    }
    assert response.headers['Deprecation'] == 'true'


def test_agent_send_message_uses_the_current_non_stream_fallback_shape(monkeypatch):
    class FakeStore:
        def __init__(self):
            self.events = []

        @staticmethod
        def get_session(session_id, user_id):
            return {}

        @staticmethod
        def create_session(user_id, scene, scope, problem, session_id):
            return {'id': session_id, 'scope': scope.to_dict(), 'problem': problem}

        def append_event(self, session_id, event, user_id):
            self.events.append({'payload': dict(event.payload), 'type': event.event_type})

        def list_recent_events(self, session_id, user_id, limit, event_type):
            return [event for event in self.events if event['type'] == event_type]

    store = FakeStore()
    requested_databases = []

    def fake_get_agent_session_store(*, database=None):
        requested_databases.append(database)
        return store

    app = Flask(__name__)
    monkeypatch.setattr(agent_module, 'current_user', SimpleNamespace(id=7101))
    monkeypatch.setattr(agent_module, 'get_agent_session_store', fake_get_agent_session_store)
    monkeypatch.setattr(agent_module, '_fetch_anomaly_context', lambda connection_id: '')

    with app.test_request_context(
        '/api/agent/send_message',
        method='POST',
        json={
            'message': 'payment-service requests are slow',
            'cluster_name': 'prod',
            'namespace': 'payments',
            'service_name': 'payment-service',
            'stream': False,
        },
    ):
        response = agent_module.send_message.__wrapped__()

    data = response.get_json()
    assert response.status_code == 200
    assert data['success'] is True
    assert data['mode'] == 'deterministic_fallback'
    assert {'analysis', 'message'} <= set(data)
    assert requested_databases == [agent_module.db]


def test_frontend_keeps_only_the_session_backed_agent_contract():
    diagnosis_agent_source = (ROOT / 'static' / 'js' / 'components' / 'agent-chat.js').read_text(encoding='utf-8')

    assert '/api/agent/sessions' in diagnosis_agent_source
    assert '/analyze' in diagnosis_agent_source
    assert '/plan' in diagnosis_agent_source
    assert '/events' in diagnosis_agent_source
    assert '/execute' in diagnosis_agent_source
    assert '/api/agent/send_message' not in diagnosis_agent_source


def test_scan_docs_reports_active_archive_duplicates_and_reference_health(tmp_path):
    docs_root = tmp_path / 'docs'
    (docs_root / 'active').mkdir(parents=True)
    (docs_root / 'archive').mkdir()
    (docs_root / 'active' / 'guide.md').write_text('# Guide\n', encoding='utf-8')
    (docs_root / 'archive' / 'guide.md').write_text('# Guide\n', encoding='utf-8')
    (docs_root / 'archive' / 'old-guide.md').write_text('# Old guide\n', encoding='utf-8')
    (docs_root / 'archive' / 'old-plain.md').write_text('# Old plain guide\n', encoding='utf-8')
    (docs_root / 'active' / 'index.md').write_text(
        '[Guide](guide.md)\n[Missing](missing.md#later)\n[Missing config](missing.yaml)\n'
        '[Legacy guide](../archive/old-guide.md)\n'
        '```text\n[Ignored fenced](missing-fenced.yaml)\n```\n'
        'Use `[Ignored inline](missing-inline.yaml)` as syntax.\n'
        '    ```text\n[After indented code](guide.md)\n'
        '~~~text\n[Ignored tilde](missing-tilde.yaml)\n~~~~\n'
        '[After tilde fence](guide.md)\n'
        '~~~text\n[Ignored before indented closer](missing-before-close.yaml)\n'
        '    ~~~\n[Still ignored after indented closer](missing-after-close.yaml)\n~~~\n'
        '[After indented closer](guide.md)\n'
        'See old-plain.md before consolidating.\n',
        encoding='utf-8',
    )

    result = scan_docs(docs_root)

    assert set(result) == {'documents', 'exact_duplicates', 'references'}
    assert {document['path'] for document in result['documents']} == {
        'active/guide.md',
        'active/index.md',
        'archive/guide.md',
        'archive/old-guide.md',
        'archive/old-plain.md',
    }
    assert result['exact_duplicates'] == [{
        'paths': ['active/guide.md', 'archive/guide.md'],
    }]
    assert result['references']['relative_markdown_links'] == [
        {'source': 'active/index.md', 'target': 'guide.md', 'exists': True},
        {'source': 'active/index.md', 'target': 'missing.md#later', 'exists': False},
        {'source': 'active/index.md', 'target': 'missing.yaml', 'exists': False},
        {'source': 'active/index.md', 'target': '../archive/old-guide.md', 'exists': True},
        {'source': 'active/index.md', 'target': 'guide.md', 'exists': True},
        {'source': 'active/index.md', 'target': 'guide.md', 'exists': True},
        {'source': 'active/index.md', 'target': 'guide.md', 'exists': True},
    ]
    assert result['references']['broken_relative_links'] == [
        {'source': 'active/index.md', 'target': 'missing.md#later'},
        {'source': 'active/index.md', 'target': 'missing.yaml'},
    ]
    assert result['references']['old_filename_references'] == [
        {
            'source': 'active/index.md',
            'filename': 'old-guide.md',
            'archive_paths': ['archive/old-guide.md'],
        },
        {
            'source': 'active/index.md',
            'filename': 'old-plain.md',
            'archive_paths': ['archive/old-plain.md'],
        },
    ]


def test_docs_integrity_cli_prints_a_read_only_text_summary(tmp_path, monkeypatch, capsys):
    docs_root = tmp_path / 'docs'
    docs_root.mkdir()
    (docs_root / 'README.md').write_text('# Docs\n', encoding='utf-8')
    monkeypatch.setattr(
        'sys.argv',
        ['check_docs_integrity.py', '--root', str(docs_root), '--format', 'text'],
    )

    main()

    output = capsys.readouterr().out
    assert 'Documents: 1' in output
    assert 'Exact duplicate groups: 0' in output
    assert 'Broken relative Markdown links: 0' in output
