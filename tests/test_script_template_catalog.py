import sqlite3
from contextlib import closing

import pytest
from flask import Flask

from api import task_center


@pytest.fixture
def catalog_client(app_context, monkeypatch):
    _, test_db = app_context
    test_db.execute('DROP TABLE IF EXISTS script_templates')
    test_db.execute('''
        CREATE TABLE script_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            runtime TEXT NOT NULL DEFAULT 'python',
            script_body TEXT NOT NULL,
            default_timeout INTEGER DEFAULT 60,
            description TEXT,
            parameters_schema TEXT DEFAULT '{}',
            tool_package_id INTEGER,
            created_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            template_key TEXT DEFAULT '',
            capability_id INTEGER
        )
    ''')

    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY='catalog-test', LOGIN_DISABLED=True)
    app.register_blueprint(task_center.task_bp)
    monkeypatch.setattr(task_center, 'db', test_db)

    try:
        with app.test_client() as client:
            yield client, test_db
    finally:
        test_db.execute('DROP TABLE IF EXISTS script_templates')


def _insert_template(db, **overrides):
    values = {
        'name': 'Template',
        'runtime': 'python',
        'script_body': 'print("hello")',
        'description': 'Template description',
        'template_key': '',
        'created_by': 1,
        'created_at': '2026-01-01 00:00:00',
    }
    values.update(overrides)
    db.insert('script_templates', values)


def test_canonical_collapses_7130_legacy_rows_and_uses_newest_representative(catalog_client):
    client, db = catalog_client
    _insert_template(
        db,
        name='Legacy duplicate',
        runtime='shell',
        script_body='echo hello',
        description='Old metadata',
        created_at='2026-01-01 00:00:00',
    )
    duplicate = {
        'name': 'Legacy duplicate',
        'runtime': 'shell',
        'script_body': 'echo hello',
        'description': 'Current metadata',
        'template_key': '',
        'created_by': 1,
        'created_at': '2026-01-02 00:00:00',
    }
    # executemany keeps the production-shaped duplicate volume inexpensive to seed.
    with closing(sqlite3.connect(db.db_path)) as conn, conn:
        conn.executemany('''
            INSERT INTO script_templates (
                name, runtime, script_body, description, template_key, created_by, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', [(
            duplicate['name'], duplicate['runtime'], duplicate['script_body'],
            duplicate['description'], duplicate['template_key'], duplicate['created_by'],
            duplicate['created_at'],
        )] * 7129)

    response = client.get('/api/tasks/script-templates?view=canonical')
    assert response.status_code == 200
    payload = response.get_json()

    assert payload['ok'] is True
    assert payload['total_records'] == 7130
    assert payload['total'] == 1
    assert payload['legacy_duplicate_count'] == 7129
    assert payload['page'] == 1
    assert payload['page_size'] == 20
    assert [item['name'] for item in payload['templates']] == ['Legacy duplicate']
    duplicate_item = payload['templates'][0]
    assert duplicate_item['id'] == 7130
    assert duplicate_item['description'] == 'Current metadata'
    assert duplicate_item['duplicate_count'] == 7130
    assert all('_canonical_rank' not in item for item in payload['templates'])


def test_legacy_default_ignores_catalog_options_and_returns_every_row(catalog_client):
    client, db = catalog_client
    _insert_template(db, name='Older', template_key='shared', created_at='2026-01-01 00:00:00')
    _insert_template(db, name='Newer', template_key='shared', created_at='2026-01-02 00:00:00')
    _insert_template(db, name='Other user', template_key='other', created_by=99,
                     created_at='2026-01-03 00:00:00')

    response = client.get('/api/tasks/script-templates?page=1&page_size=1&q=Older')
    assert response.status_code == 200
    payload = response.get_json()

    assert set(payload) == {'ok', 'templates'}
    assert payload['ok'] is True
    assert [item['id'] for item in payload['templates']] == [3, 2, 1]
    assert all('duplicate_count' not in item for item in payload['templates'])


def test_canonical_search_and_pagination_count_matching_raw_and_grouped_rows(catalog_client):
    client, db = catalog_client
    _insert_template(db, name='CPU profiler', runtime='python', script_body='cpu old',
                     description='Old metadata', template_key='cpu',
                     created_at='2026-01-01 00:00:00')
    _insert_template(db, name='CPU profiler current', runtime='python', script_body='cpu current',
                     description='Current metadata', template_key='cpu',
                     created_at='2026-01-04 00:00:00')
    _insert_template(db, name='Memory report', runtime='shell', script_body='heap dump',
                     description='Heap inspection', template_key='memory',
                     created_at='2026-01-03 00:00:00')
    _insert_template(db, name='Legacy cleanup', runtime='shell', script_body='rm /tmp/cache',
                     description='Filesystem cleanup', template_key='',
                     created_at='2026-01-02 00:00:00')
    _insert_template(db, name='Legacy cleanup', runtime='shell', script_body='rm /tmp/cache',
                     description='Filesystem cleanup current', template_key='',
                     created_at='2026-01-02 12:00:00')

    first_page = client.get('/api/tasks/script-templates?view=canonical&q=shell&page=1&page_size=1')
    assert first_page.status_code == 200
    first = first_page.get_json()
    assert first['total_records'] == 3
    assert first['total'] == 2
    assert first['legacy_duplicate_count'] == 1
    assert first['page'] == 1
    assert first['page_size'] == 1
    assert [(item['name'], item['duplicate_count']) for item in first['templates']] == [
        ('Memory report', 1),
    ]

    second_page = client.get('/api/tasks/script-templates?view=canonical&q=shell&page=2&page_size=1')
    assert second_page.status_code == 200
    second = second_page.get_json()
    assert second['page'] == 2
    assert [(item['name'], item['duplicate_count']) for item in second['templates']] == [
        ('Legacy cleanup', 2),
    ]


@pytest.mark.parametrize(('query', 'expected_name'), [
    ('CPU', 'CPU profiler current'),
    ('Current metadata', 'CPU profiler current'),
    ('python', 'CPU profiler current'),
])
def test_canonical_search_matches_name_description_and_runtime(catalog_client, query, expected_name):
    client, db = catalog_client
    _insert_template(db, name='CPU profiler old', runtime='python', script_body='cpu old',
                     description='Old metadata', template_key='cpu',
                     created_at='2026-01-01 00:00:00')
    _insert_template(db, name='CPU profiler current', runtime='python', script_body='cpu current',
                     description='Current metadata', template_key='cpu',
                     created_at='2026-01-02 00:00:00')
    _insert_template(db, name='Unrelated', runtime='shell', script_body='echo other',
                     description='Other description', template_key='other',
                     created_at='2026-01-03 00:00:00')

    response = client.get('/api/tasks/script-templates', query_string={
        'view': 'canonical', 'q': query,
    })
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['total_records'] == 2
    assert payload['total'] == 1
    assert payload['legacy_duplicate_count'] == 1
    assert [item['name'] for item in payload['templates']] == [expected_name]
    assert payload['templates'][0]['duplicate_count'] == 2


def test_distinct_stable_keys_do_not_collapse_identical_scripts(catalog_client):
    client, db = catalog_client
    _insert_template(db, name='Shared old', script_body='echo same', template_key='key-a',
                     created_at='2026-01-01 00:00:00')
    _insert_template(db, name='Shared current', script_body='echo same', template_key='key-a',
                     created_at='2026-01-04 00:00:00')
    _insert_template(db, name='Shared current', script_body='echo same', template_key='key-b',
                     created_at='2026-01-03 00:00:00')
    _insert_template(db, name='Shared current', script_body='echo same', template_key='',
                     created_at='2026-01-02 00:00:00')
    _insert_template(db, name='Shared current', script_body='echo same', template_key='',
                     created_at='2026-01-02 12:00:00')

    response = client.get('/api/tasks/script-templates?view=canonical')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['total_records'] == 5
    assert payload['total'] == 3
    assert payload['legacy_duplicate_count'] == 2
    assert [item['id'] for item in payload['templates']] == [2, 3, 5]
    assert [item['duplicate_count'] for item in payload['templates']] == [2, 1, 2]


def test_canonical_page_size_is_capped_at_100(catalog_client):
    client, db = catalog_client
    _insert_template(db, name='Only template')

    response = client.get('/api/tasks/script-templates?view=canonical&page_size=500')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['page_size'] == 100
    assert len(payload['templates']) == 1


def test_canonical_supports_legacy_schema_without_template_key(catalog_client):
    client, db = catalog_client
    db.execute('DROP TABLE script_templates')
    db.execute('''
        CREATE TABLE script_templates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            runtime TEXT NOT NULL DEFAULT 'python',
            script_body TEXT NOT NULL,
            description TEXT,
            created_by INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')
    db.execute('''
        INSERT INTO script_templates (name, runtime, script_body, description, created_by, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', ('No key column', 'python', 'print("hello")', 'Template description', 1,
          '2026-01-01 00:00:00'))
    db.execute('''
        INSERT INTO script_templates (name, runtime, script_body, description, created_by, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
    ''', ('No key column', 'python', 'print("hello")', 'Template description', 1,
          '2026-01-02 00:00:00'))

    response = client.get('/api/tasks/script-templates?view=canonical')
    assert response.status_code == 200
    payload = response.get_json()
    assert payload['total_records'] == 2
    assert payload['total'] == 1
    assert payload['templates'][0]['id'] == 2
    assert payload['templates'][0]['duplicate_count'] == 2
