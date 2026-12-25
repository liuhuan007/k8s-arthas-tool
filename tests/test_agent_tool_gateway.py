#!/usr/bin/env python3
"""Agent Tool Gateway 单元测试"""
import pytest
import json
import sys
import os

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.agent_tool_gateway import AgentToolGateway


class TestAgentToolGateway:
    """AgentToolGateway 单元测试"""

    def setup_method(self):
        """每个测试方法前执行"""
        self.gateway = AgentToolGateway()
        self.gateway.db = type(
            "FakeDatabase",
            (),
            {
                "fetch_all": staticmethod(lambda *args, **kwargs: []),
                "fetch_one": staticmethod(lambda *args, **kwargs: None),
            },
        )()

    def test_register_tool(self):
        """测试注册工具"""
        def test_handler(params, context):
            return {"result": "ok"}

        self.gateway.register_tool(
            name="test_tool",
            handler=test_handler,
            description="测试工具",
            parameters={"type": "object"},
            risk_level="low"
        )

        assert "test_tool" in self.gateway.tools

    def test_get_tool_definitions(self):
        """测试获取工具定义"""
        tools = self.gateway.get_tool_definitions()

        assert len(tools) > 0
        assert any(t['name'] == 'execute_capability' for t in tools)
        assert all('handler' not in tool for tool in tools)

    def test_execute_tool_success(self):
        """测试执行工具成功"""
        result = self.gateway.execute_tool(
            tool_name="list_capabilities",
            params={},
            user_id=1
        )

        assert result['success'] is True
        assert 'result' in result

    def test_execute_tool_not_found(self):
        """测试执行不存在的工具"""
        result = self.gateway.execute_tool(
            tool_name="nonexistent_tool",
            params={},
            user_id=1
        )

        assert result['success'] is False
        assert 'not found' in result['error'].lower()

    def test_execute_tool_with_context(self):
        """测试执行工具时传递上下文"""
        result = self.gateway.execute_tool(
            tool_name="get_pod_status",
            params={"pod_name": "test-pod", "namespace": "default"},
            user_id=1,
            context={"connection_id": "test-connection"}
        )

        assert result['success'] is True

    def test_execution_status_uses_result_json_log_refs_and_evidence_refs(self):
        run = {
            'id': 'run-123',
            'status': 'success',
            'execution_type': 'diagnosis',
            'exit_code': 0,
            'started_at': '2026-07-25T10:00:00',
            'finished_at': '2026-07-25T10:00:01',
            'error_message': '',
            'log_path': 'run-123/execution.log',
            'result_json': json.dumps({
                'summary': {'message': 'done'},
                'exit_code': 0,
                'artifact_refs': [],
                'log_ref': {'path': 'run-123/execution.log'},
            }),
        }
        steps = [{
            'step_number': 1,
            'step_name': 'dashboard',
            'status': 'success',
            'result_json': json.dumps({'summary': {'stdout': 'ok'}}),
            'log_path': 'run-123/execution.log',
            'evidence_refs_json': json.dumps([{'run_id': 'run-123'}]),
        }]
        self.gateway.db = type(
            'FakeDatabase',
            (),
            {
                'fetch_one': staticmethod(lambda *args, **kwargs: run),
                'fetch_all': staticmethod(lambda *args, **kwargs: steps),
            },
        )()

        result = self.gateway._get_execution_status({'run_id': 'run-123'}, {'user_id': 7})

        assert result['run_id'] == 'run-123'
        assert result['execution_type'] == 'diagnosis'
        assert result['result']['summary']['message'] == 'done'
        assert result['log_path'].endswith('execution.log')
        assert result['steps'][0]['result']['summary']['stdout'] == 'ok'
        assert result['steps'][0]['evidence_refs'] == [{'run_id': 'run-123'}]
        assert 'output' not in result['steps'][0]

    def test_execution_status_is_scoped_to_authenticated_user(self):
        queries = []

        def fetch_one(sql, params=()):
            queries.append((sql, params))
            if 'FROM users' in sql:
                return {'role': 'user'}
            return None

        self.gateway.db = type(
            'FakeDatabase',
            (),
            {'fetch_one': staticmethod(fetch_one), 'fetch_all': staticmethod(lambda *args, **kwargs: [])},
        )()

        result = self.gateway._get_execution_status({'run_id': 'run-other'}, {'user_id': 7})

        assert result == {'error': 'Execution run-other not found'}
        run_query = next(item for item in queries if 'FROM task_logs' in item[0])
        assert 'user_id = ?' in run_query[0]
        assert run_query[1] == ('run-other', 7)


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
