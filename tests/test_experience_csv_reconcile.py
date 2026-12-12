import json

from services import experience_csv_reconcile_service as service


class Cursor:
    def __init__(self):
        self.registry = {}
        self.terms = {}
        self.topics = set()
        self.result = []

    def execute(self, sql, args=()):
        if sql.startswith('SELECT topic_key FROM experience_search_term'):
            self.result = [{'topic_key': self.terms[args[0]]}] if args[0] in self.terms else []
        elif sql.startswith('INSERT IGNORE INTO experience_external_terms'):
            key, term, questions, source = args
            self.registry.setdefault(key, dict(topic_key=key, search_term=term, source_questions=questions, source_kind=source))
        elif sql.startswith('SELECT topic_key,search_term,source_questions FROM experience_external_terms'):
            self.result = [self.registry[args[0]]] if args else list(self.registry.values())
        elif sql.startswith('INSERT INTO experience_topic '):
            self.topics.add(args[0])
        elif sql.startswith('INSERT IGNORE INTO experience_search_term'):
            self.terms[args[1]] = args[0]
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self.result[0] if self.result else None

    def fetchall(self):
        return self.result


def test_new_csv_term_is_idempotent_and_survives_rebuild():
    cur = Cursor()
    assert service.insert_external(cur, '猫砂推荐', ['猫砂推荐'], 'csv_keyword')
    key = cur.terms['猫砂推荐']
    assert json.loads(cur.registry[key]['source_questions']) == ['猫砂推荐']
    assert cur.registry[key]['source_kind'] == 'csv_keyword'
    assert not service.insert_external(cur, '猫砂推荐', ['猫砂推荐'], 'csv_keyword')
    cur.terms.clear()
    service.restore_external(cur)
    assert cur.terms == {'猫砂推荐': key}


def test_existing_knowledge_term_is_not_replaced():
    cur = Cursor(); cur.terms['猫砂除臭'] = 'existing'
    assert not service.insert_external(cur, '猫砂除臭', ['猫砂除臭'], 'csv_keyword')
    assert cur.terms['猫砂除臭'] == 'existing'
    assert not cur.registry


def test_old_snapshot_keeps_original_questions():
    cur = Cursor()
    assert service.insert_external(cur, '旧检索词', ['原始知识库问题'], 'old_snapshot')
    row = next(iter(cur.registry.values()))
    assert json.loads(row['source_questions']) == ['原始知识库问题']
    assert row['source_kind'] == 'old_snapshot'


def test_existing_csv_word_does_not_duplicate_old_snapshot_word():
    cur = Cursor()
    service.insert_external(cur, '猫砂推荐', ['原始问题'], 'old_snapshot')
    assert not service.insert_external(cur, '猫砂推荐', ['猫砂推荐'], 'csv_keyword')
    assert len(cur.registry) == 1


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
