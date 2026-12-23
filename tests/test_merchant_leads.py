import sqlite3

import pytest
from flask import Flask

from api.merchant_lead_api import merchant_lead_api


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('MERCHANT_LEADS_DB', str(tmp_path / 'leads.sqlite3'))
    monkeypatch.setenv('MINIPROGRAM_ADMIN_TOKEN', 'test-admin-token')
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY='test-only')
    app.register_blueprint(merchant_lead_api)
    return app.test_client()


@pytest.fixture
def payload():
    return dict(company='测试店铺', contact='测试联系人', phone='13800000000',
                category='宠物用品', message='希望了解合作方式', consent=True)


def test_save_retrieve_and_deduplicate(client, payload):
    first = client.post('/api/merchant-leads', json=payload)
    assert first.status_code == 201
    assert client.post('/api/merchant-leads', json=payload).json['id'] == first.json['id']
    assert client.get('/api/admin/merchant-leads').status_code == 401
    response = client.get('/api/admin/merchant-leads', headers={'X-Admin-Token': 'test-admin-token'})
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert len(response.json['items']) == 1
    assert response.json['items'][0]['company'] == payload['company']
    assert response.json['items'][0]['consent_version'] == 'merchant-contact-v1'


@pytest.mark.parametrize('change', [dict(phone='123'), dict(consent=False),
    dict(company=' '), dict(category='无效品类'), dict(message='长' * 1001), dict(contact=['错误'])])
def test_reject_invalid(client, payload, change):
    payload.update(change)
    assert client.post('/api/merchant-leads', json=payload).status_code == 400


def test_bad_json_and_body_limit(client):
    assert client.post('/api/merchant-leads', json=[]).status_code == 400
    assert client.post('/api/merchant-leads', data='{', content_type='application/json').status_code == 400
    assert client.post('/api/merchant-leads', data='x' * 16385, content_type='application/json').status_code == 413
    assert client.post('/api/merchant-leads', data='company=a').status_code == 415


def test_rate_limit_and_retry(client, payload):
    for i in range(10):
        payload['company'] = '测试店铺%s' % i
        assert client.post('/api/merchant-leads', json=payload).status_code == 201
    # A retry of an already saved request is safe even after reaching the cap.
    assert client.post('/api/merchant-leads', json=payload).status_code == 201
    payload['company'] = '新店铺'
    assert client.post('/api/merchant-leads', json=payload).status_code == 429


def test_storage_failure_never_reports_success(client, payload, monkeypatch):
    def fail(*args):
        raise sqlite3.OperationalError('private database path')
    monkeypatch.setattr('api.merchant_lead_api.save_lead', fail)
    response = client.post('/api/merchant-leads', json=payload)
    assert response.status_code == 503
    assert response.json['ok'] is False
    assert 'private database path' not in response.get_data(as_text=True)


def test_reverse_proxy_real_ip_isolates_rate_limit(client, payload):
    for i in range(10):
        body = {**payload, 'company': f'商家A-{i}'}
        r = client.post('/api/merchant-leads', json=body, headers={'X-Real-IP': '203.0.113.10'})
        assert r.status_code == 201
    # Same IP hits 429 on 11th submission
    r_cap = client.post('/api/merchant-leads', json={**payload, 'company': '商家A-11'}, headers={'X-Real-IP': '203.0.113.10'})
    assert r_cap.status_code == 429
    # Different merchant IP behind local Nginx proxy still succeeds
    r_other = client.post('/api/merchant-leads', json={**payload, 'company': '商家B-1'}, headers={'X-Real-IP': '203.0.113.20'})
    assert r_other.status_code == 201


def test_structured_merchant_type_filters_and_followup_update(client):
    headers = {'X-Admin-Token': 'test-admin-token'}
    # 1. Explicit merchant_type + +86 phone cleanup
    r1 = client.post('/api/merchant-leads', json={
        'company': '星宠品牌',
        'contact': '李经理',
        'phone': '+86 138 0013 8000',
        'category': '宠物食品',
        'merchant_type': 'brand',
        'message': '【品牌方 / 渠道商】希望入驻试吃活动',
        'consent': True,
    }, headers={'X-Real-IP': '198.51.100.1'})
    assert r1.status_code == 201
    lead1_id = r1.json['id']

    # 2. Legacy submission without explicit merchant_type (inferred from message prefix)
    r2 = client.post('/api/merchant-leads', json={
        'company': '望京萌宠馆',
        'contact': '王店长',
        'phone': '13900139000',
        'category': '宠物服务',
        'message': '【线下门店】希望参与冰箱贴到店核销',
        'consent': True,
    }, headers={'X-Real-IP': '198.51.100.2'})
    assert r2.status_code == 201
    lead2_id = r2.json['id']

    # Filter by merchant_type=store
    r_store = client.get('/api/admin/merchant-leads?merchant_type=store', headers=headers)
    assert r_store.status_code == 200
    body = r_store.json
    assert body['total'] == 1
    assert body['counts']['all'] == 2
    assert body['counts']['pending'] == 2
    assert body['items'][0]['id'] == lead2_id
    assert body['items'][0]['merchant_type'] == 'store'
    assert body['items'][0]['merchant_type_label'] == '线下门店'
    assert body['items'][0]['clean_message'] == '希望参与冰箱贴到店核销'

    # Filter by search query
    r_q = client.get('/api/admin/merchant-leads?q=13800138000', headers=headers)
    assert r_q.json['total'] == 1
    assert r_q.json['items'][0]['company'] == '星宠品牌'

    # Update follow-up status & note via PATCH
    assert client.patch(f'/api/admin/merchant-leads/{lead1_id}', json={'status': 'contacted'}).status_code == 401
    r_patch = client.patch(
        f'/api/admin/merchant-leads/{lead1_id}',
        json={'status': 'contacted', 'note': '已加微信约下周寄样'},
        headers=headers,
    )
    assert r_patch.status_code == 200
    assert r_patch.json['item']['status'] == 'contacted'
    assert r_patch.json['item']['status_label'] == '已联系'
    assert r_patch.json['item']['note'] == '已加微信约下周寄样'

    # Invalid status -> 400; missing id -> 404
    assert client.patch(f'/api/admin/merchant-leads/{lead1_id}', json={'status': 'bad'}, headers=headers).status_code == 400
    assert client.patch('/api/admin/merchant-leads/nonexistent', json={'status': 'contacted'}, headers=headers).status_code == 404


def test_legacy_sqlite_table_auto_migrates(tmp_path, monkeypatch):
    db_path = tmp_path / 'legacy.sqlite3'
    conn = sqlite3.connect(str(db_path))
    conn.execute('''CREATE TABLE merchant_leads (
        id TEXT PRIMARY KEY, created_at INTEGER NOT NULL,
        payload TEXT NOT NULL, fingerprint TEXT NOT NULL, client_hash TEXT NOT NULL)''')
    conn.execute(
        'INSERT INTO merchant_leads VALUES (?, ?, ?, ?, ?)',
        ('legacy001', 1766000000, '{"company":"旧商家","contact":"赵总","phone":"13700001111","category":"其他","message":"【线下门店】旧数据","consent":true}', 'fp1', 'ch1'),
    )
    conn.commit()
    conn.close()

    monkeypatch.setenv('MERCHANT_LEADS_DB', str(db_path))
    monkeypatch.setenv('MINIPROGRAM_ADMIN_TOKEN', 'test-admin-token')
    app = Flask(__name__)
    app.config.update(TESTING=True, SECRET_KEY='test-only')
    app.register_blueprint(merchant_lead_api)
    c = app.test_client()

    res = c.get('/api/admin/merchant-leads', headers={'X-Admin-Token': 'test-admin-token'})
    assert res.status_code == 200
    assert res.json['total'] == 1
    assert res.json['items'][0]['status'] == 'pending'
    assert res.json['items'][0]['merchant_type'] == 'store'
    upd = c.patch('/api/admin/merchant-leads/legacy001', json={'status': 'onboarded', 'note': '已签约'}, headers={'X-Admin-Token': 'test-admin-token'})
    assert upd.status_code == 200
    assert upd.json['item']['status'] == 'onboarded'
