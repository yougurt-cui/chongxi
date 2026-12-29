import pytest
from services.pipeline_task_dashboard_service import classify_task


@pytest.mark.parametrize('row,expected', [
    ({'task_status': 'cancelled', 'blocker_code': 'x', 'mapping_mismatch': True}, 'cancelled'),
    ({'task_status': 'processing', 'blocker_code': 'x', 'queue_task_id': 't'}, 'attention'),
    ({'task_status': 'done', 'mapping_mismatch': True}, 'attention'),
    ({'task_status': 'done', 'queue_task_id': 't', 'result_stage': 'provisional'}, 'processing'),
    ({'task_status': 'done', 'result_stage': 'provisional'}, 'attention'),
    ({'task_status': 'need_review'}, 'attention'),
    ({'task_status': 'waiting_input'}, 'attention'),
    ({'task_status': 'done', 'result_stage': 'official'}, 'completed'),
    ({'task_status': 'created'}, 'processing'),
])
def test_task_category_is_exclusive_and_prioritizes_blockers(row, expected):
    assert classify_task(row) == expected


def test_pagination_happens_after_classification(monkeypatch):
    from unittest.mock import MagicMock
    from services import pipeline_task_dashboard_service as dashboard

    def row(i, status):
        return {'id': str(i), 'task_type': 'test', 'task_status': status,
                'payload_json': '{}', 'updated_at': '2026-12-29 00:00:00', 'error_message': None}

    rows = [row(i, 'done') for i in range(200)] + [row(i, 'failed') for i in range(200, 205)]
    cursor = MagicMock()
    cursor.fetchall.side_effect = [rows[:200], rows[200:]]
    conn = MagicMock()
    conn.__enter__.return_value = conn
    conn.cursor.return_value.__enter__.return_value = cursor
    monkeypatch.setattr(dashboard.jobs, 'init_db', lambda: None)
    monkeypatch.setattr(dashboard.jobs, '_connect', lambda: conn)
    result = dashboard.list_tasks('attention', page=2, page_size=2)
    assert [item['task_id'] for item in result['items']] == ['202', '203']
    assert result['has_next'] is True


def test_dashboard_endpoint_requires_login_and_passes_view(monkeypatch):
    from flask import Flask
    from api.orchestrator_api import orchestrator_api
    from services import pipeline_task_dashboard_service as dashboard

    calls = []
    monkeypatch.setattr(dashboard, 'list_tasks', lambda view, page: calls.append((view, page)) or {'ok': True, 'items': []})
    monkeypatch.setenv('MINIPROGRAM_ADMIN_TOKEN', 'test-token')
    app = Flask(__name__)
    app.secret_key = 'test'
    app.register_blueprint(orchestrator_api)
    client = app.test_client()
    assert client.get('/api/orchestrator/task-dashboard').status_code == 401
    with client.session_transaction() as session:
        session['workbench_user'] = {'role': 'data_admin'}
    response = client.get('/api/orchestrator/task-dashboard?view=completed&page=2')
    assert response.status_code == 200
    assert calls == [('completed', 2)]


@pytest.mark.parametrize('reason', [
    '产品、配方或原料身份尚未全部确认',
    '严格原料门禁尚未通过',
    '原料科学属性尚未全部审核通过',
    '等待确认配方身份',
    '执行中断，需先核验已有结果后恢复任务',
    '配方关联不一致：标准化配方 377，当前映射配方 304，请先核对身份',
])
def test_queued_tasks_waiting_for_human_review_require_attention(reason):
    assert classify_task({'task_status': 'done', 'queue_task_id': 't', 'waiting_reason': reason}) == 'attention'


@pytest.mark.parametrize('reason', [None, '', '当前流程仍在执行', '等待当前流程结束', '同一配方仍在计算',
                                    '审核信息已更新，等待重新检查', '重算准备失败，稍后重试：临时错误'])
def test_queued_tasks_waiting_for_background_work_stay_processing(reason):
    assert classify_task({'task_status': 'done', 'queue_task_id': 't', 'waiting_reason': reason}) == 'processing'


def test_cancelled_task_remains_cancelled_even_with_review_wait():
    assert classify_task({'task_status': 'cancelled', 'queue_task_id': 't',
                          'waiting_reason': '产品、配方或原料身份尚未全部确认'}) == 'cancelled'
