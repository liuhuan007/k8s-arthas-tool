#!/usr/bin/env python3
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from models.db import Database
from services.run_log_store import RunLogStore
from services.workflow_engine import WorkflowEngine


@pytest.fixture
def engine(tmp_path):
    database = Database.for_path(tmp_path / 'workflow.db')
    database.initialize()
    workflow = WorkflowEngine()
    workflow.db = database
    workflow.task_run_root = tmp_path / 'task-logs'
    return workflow


def test_create_run_uses_authoritative_task_log_fields(engine):
    run_id = engine._create_run(
        capability_id=1,
        connection_id='test-connection',
        params={'test': 'value'},
        user_id=1,
    )

    run = engine.get_run_status(run_id)
    assert run_id.startswith('run-')
    assert run['status'] == 'running'
    assert run['capability_id'] == '1'
    assert run['execution_type'] == 'diagnosis'
    assert 'run_type' not in run


def test_create_step_uses_result_json_instead_of_removed_command_column(engine):
    run_id = engine._create_run(1, 'test-connection', {}, user_id=1)

    step_id = engine._create_step(
        run_id=run_id,
        step_number=1,
        step_data={'command': 'dashboard -n 1', 'desc': 'Get JVM status'},
    )

    step = engine.get_step_logs(run_id)[0]
    assert step_id > 0
    assert step['step_number'] == 1
    assert 'command' not in step
    assert json.loads(step['result_json'])['input']['command'] == 'dashboard -n 1'


def test_update_step_status_spills_output_to_step_log(engine):
    run_id = engine._create_run(1, 'test-connection', {}, user_id=1)
    step_id = engine._create_step(run_id, 1, {'command': 'dashboard -n 1'})

    engine._update_step_status(
        step_id,
        'success',
        output='o' * 5000,
        run_id=run_id,
    )

    step = engine.get_step_logs(run_id)[0]
    result = json.loads(step['result_json'])
    assert step['status'] == 'success'
    assert 'output' not in step
    assert result['summary']['stdout'] == 'o' * 2000
    assert result['summary']['stdout_truncated'] is True
    assert step['log_path'] == f'{run_id}/execution.log'
    assert RunLogStore(engine.task_run_root).resolve_log_path(step['log_path']).is_file()
    assert step['finished_at']


def test_substitute_params(engine):
    result = engine._substitute_params(
        'trace ${class} ${method} -n 10',
        {'class': 'com.example.Service', 'method': 'process'},
    )
    assert result == 'trace com.example.Service process -n 10'


def test_substitute_params_with_step_output(engine):
    result = engine._substitute_params(
        'thread ${step1.output}',
        {'step1': {'output': 'pool-1-thread-3'}},
    )
    assert result == 'thread pool-1-thread-3'


def test_evaluate_condition_contains(engine):
    params = {'step2': {'output': 'pool-1-thread-3 RUNNABLE'}}
    assert engine._evaluate_condition("step2.output contains 'RUNNABLE'", params) is True
    assert engine._evaluate_condition("step2.output contains 'BLOCKED'", params) is False


def test_evaluate_condition_equals(engine):
    params = {'step1': {'status': 'success'}}
    assert engine._evaluate_condition("step1.status == 'success'", params) is True
    assert engine._evaluate_condition("step1.status == 'failed'", params) is False


def test_is_retryable(engine):
    retry_policy = {
        'retryable_step_types': ['arthas_command', 'llm_analysis'],
        'non_retryable_step_types': ['redefine', 'mc'],
    }
    assert engine._is_retryable('arthas_command', retry_policy) is True
    assert engine._is_retryable('llm_analysis', retry_policy) is True
    assert engine._is_retryable('redefine', retry_policy) is False
    assert engine._is_retryable('mc', retry_policy) is False
    assert engine._is_retryable('unknown', retry_policy) is True


def test_cancel_run(engine):
    run_id = engine._create_run(1, 'test-connection', {}, user_id=1)
    assert engine.cancel_run(run_id) is True
    assert engine.get_run_status(run_id)['status'] == 'cancelled'


def test_cancel_run_completed(engine):
    run_id = engine._create_run(1, 'test-connection', {}, user_id=1)
    engine._update_run_status(run_id, 'success')
    assert engine.cancel_run(run_id) is False
