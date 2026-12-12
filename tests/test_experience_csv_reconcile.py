import json

from services import experience_csv_reconcile_service as service


class Cursor:
    def __init__(self):
        self.terms = {}
        self.result = []
        self.updates = []

    def execute(self, sql, args=()):
        if sql.startswith('SELECT topic_key FROM experience_search_term'):
            self.result = [{'topic_key': self.terms[args[0]]['topic_key']}] if args[0] in self.terms else []
        elif sql.startswith('INSERT INTO experience_topic '):
            pass
        elif sql.startswith('INSERT IGNORE INTO experience_search_term'):
            key, term, questions, kind = args
            self.terms[term] = dict(topic_key=key, search_term=term, source_questions=questions, source_kind=kind)
        elif sql.startswith('SELECT topic_key, search_term FROM experience_search_term'):
            self.result = [row for row in self.terms.values() if row['source_kind'] == 'csv_keyword']
        elif sql.startswith('UPDATE experience_search_term SET'):
            self.updates.append(args)
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return self.result


def test_new_csv_term_is_idempotent_and_source_is_recorded():
    cur = Cursor()
    assert service.insert_external(cur, '猫砂推荐', ['猫砂推荐'], 'csv_keyword')
    row = cur.terms['猫砂推荐']
    assert json.loads(row['source_questions']) == ['猫砂推荐']
    assert row['source_kind'] == 'csv_keyword'
    assert not service.insert_external(cur, '猫砂推荐', ['猫砂推荐'], 'csv_keyword')


def test_existing_knowledge_term_is_not_replaced():
    cur = Cursor(); cur.terms['猫砂除臭'] = {'topic_key':'existing'}
    assert not service.insert_external(cur, '猫砂除臭', ['猫砂除臭'], 'csv_keyword')
    assert cur.terms['猫砂除臭']['topic_key'] == 'existing'


def test_old_snapshot_keeps_original_questions():
    cur = Cursor()
    assert service.insert_external(cur, '旧检索词', ['原始知识库问题'], 'old_snapshot')
    row = cur.terms['旧检索词']
    assert json.loads(row['source_questions']) == ['原始知识库问题']
    assert row['source_kind'] == 'old_snapshot'


def test_csv_classification_uses_generated_term_classifier(monkeypatch):
    cur = Cursor(); service.insert_external(cur, '猫咪软便', ['猫咪软便'], 'csv_keyword')
    monkeypatch.setattr(service.experience, 'classify_terms', lambda fields, terms: {
        terms[0]: ('软便', '异常', '问题类', '观察现象', '症状与表现')})
    assert service.classify_pending_csv(cur) == {'pending': 1, 'classified': 1, 'failed_batches': 0}
    assert cur.updates[0][:6] == ('猫', '症状与表现', '软便', '异常', '问题类', '观察现象')


def test_failed_model_classification_remains_retryable(monkeypatch):
    cur = Cursor(); service.insert_external(cur, '体外驱虫', ['体外驱虫'], 'csv_keyword')
    def fail(*args): raise ValueError('model error')
    monkeypatch.setattr(service.experience, 'classify_terms', fail)
    assert service.classify_pending_csv(cur) == {'pending': 1, 'classified': 0, 'failed_batches': 1}
    assert not cur.updates


def test_endpoint_requires_admin_and_validates_request(monkeypatch):
    from flask import Flask
    from api.db_sync_api import db_sync_api
    app = Flask(__name__); app.secret_key = 'test'; app.register_blueprint(db_sync_api)
    monkeypatch.setenv('MINIPROGRAM_ADMIN_TOKEN', 'test-token')
    monkeypatch.setattr(service, 'reconcile', lambda dry_run=False, filename=None: {'ok': True, 'dry_run': dry_run})
    client = app.test_client()
    assert client.post('/api/sync/experience-terms/reconcile', json={'dry_run': True}).status_code == 401
    headers = {'X-Admin-Token': 'test-token'}
    assert client.post('/api/sync/experience-terms/reconcile', json={'dry_run': 'true'}, headers=headers).status_code == 400
    response = client.post('/api/sync/experience-terms/reconcile', json={'dry_run': True}, headers=headers)
    assert response.status_code == 200 and response.json['dry_run'] is True


def test_only_comment_csv_can_be_selected():
    import pytest
    for filename in ('../search_comments_bad.csv', 'search_contents_foo.csv', ''):
        with pytest.raises(ValueError):
            service.reconcile(dry_run=True, filename=filename)
