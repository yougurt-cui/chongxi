import base64
import json
from io import BytesIO
from types import SimpleNamespace
import threading

import pytest
from flask import Flask
from PIL import Image
from werkzeug.datastructures import FileStorage

from services import miniprogram_image_generation_service as service
from api import miniprogram_image_generation_api as api


def photo(fmt='PNG', size=(80, 60)):
    out = BytesIO()
    Image.new('RGB', size, 'orange').save(out, fmt)
    return out.getvalue()


def upload(content=None):
    return FileStorage(stream=BytesIO(photo() if content is None else content), filename='pet.png')


@pytest.mark.parametrize('prompt', ['', ' ', '猫' * (service.PROMPT_LIMIT + 1)])
def test_prompt_rejected(prompt):
    with pytest.raises(ValueError):
        service.validate_input(upload(), prompt, 'r' * 16)


def test_normalize_and_unicode():
    content, prompt, _ = service.validate_input(upload(photo(size=(3000, 1500))), '🐈' * service.PROMPT_LIMIT, 'r' * 16)
    with Image.open(BytesIO(content)) as image:
        assert image.format == 'JPEG'
        assert image.size == (2048, 1024)
    assert len(prompt) == service.PROMPT_LIMIT


@pytest.mark.parametrize('content', [b'bad', photo('GIF'), photo(size=(14, 20)), photo(size=(500, 20)), b'x' * (service.MAX_BYTES + 1)])
def test_bad_image(content):
    with pytest.raises(ValueError):
        service.validate_input(upload(content), '猫', 'r' * 16)


@pytest.fixture
def runtime(monkeypatch):
    rows, jobs, calls = {}, [], []
    monkeypatch.setattr(service, 'init_tables', lambda: None)
    monkeypatch.setattr(service, '_expire', lambda user: None)
    monkeypatch.setattr(service, 'get_image_config', lambda: dict(api_key='test-key', model='test-model', base_url='https://ark.test/api/v3'))
    monkeypatch.setattr(service, '_slots', threading.BoundedSemaphore(4))
    def find(user, *, task_id=None, request_id=None):
        return next((r.copy() for r in rows.values() if r['user_id'] == user and (r['id'] == task_id if task_id else r['request_id'] == request_id)), None)
    def insert(row):
        if any(r['user_id'] == row['user_id'] and r['status'] in ('pending', 'generating') for r in rows.values()):
            raise service.pymysql.IntegrityError(1062, 'duplicate')
        rows[row['id']] = row.copy()
    def update(task_id, status, **kw):
        if rows[task_id]['status'] in ('pending', 'generating'):
            if kw.get('emoji_items') is not None:
                kw['emoji_items_json'] = json.dumps(kw.pop('emoji_items'), ensure_ascii=False)
            rows[task_id].update(status=status, **kw)
    monkeypatch.setattr(service, '_find', find)
    monkeypatch.setattr(service, '_insert', insert)
    monkeypatch.setattr(service, '_update', update)
    def input_image(user, task_id):
        row = rows.get(task_id)
        if not row or row['user_id'] != user or '_input_content' not in row:
            raise LookupError('图片不存在')
        return {'image_data': row['_input_content'], 'content_type': row['_input_type']}
    monkeypatch.setattr(service, 'get_input_image', input_image)
    monkeypatch.setattr(service, '_executor', SimpleNamespace(submit=lambda fn, *args: jobs.append((fn, args))))
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def raise_for_status(self): pass
        def json(self): return {'data': [{'b64_json': base64.b64encode(photo()).decode()}]}
    def post(url, **kw):
        calls.append((url, kw))
        return Response()
    monkeypatch.setattr(service.requests, 'post', post)
    monkeypatch.setattr(service, 'upload_moment_image', lambda image, **kw: {'ok': True, 'item': {'url': '/api/miniprogram/moment-images/output'}})
    def auth(token):
        if token not in ('alice', 'bob'): raise PermissionError()
        return {'id': token}
    monkeypatch.setattr(api, 'require_user_by_token', auth)
    app = Flask(__name__)
    app.register_blueprint(api.image_generation_api)
    return app.test_client(), rows, jobs, calls


URL = '/api/miniprogram/image-generations'

def submit(client, prompt='画猫', request_id='r' * 16):
    return client.post(URL, headers={'Authorization': 'Bearer alice'}, data={'image': (BytesIO(photo()), 'cat.png'), 'prompt': prompt, 'request_id': request_id})


def test_full_flow_idempotency_and_owner(runtime):
    client, rows, jobs, calls = runtime
    assert client.post(URL).status_code == 401
    created = submit(client)
    assert created.status_code == 202
    task = created.json['item']
    assert task['status'] == 'pending'
    assert submit(client).json['item']['id'] == task['id']
    assert len(jobs) == 1
    assert submit(client, prompt='画狗').status_code == 400
    assert submit(client, request_id='s' * 16).status_code == 429
    assert client.get(URL + '/' + task['id'], headers={'Authorization': 'Bearer bob'}).status_code == 404
    fn, args = jobs.pop()
    fn(*args)
    result = client.get(URL + '/' + task['id'], headers={'Authorization': 'Bearer alice'})
    assert result.json['item']['status'] == 'succeeded'
    assert result.json['item']['image_url'].endswith('/output')
    assert set(result.json['item']) == {'id', 'status', 'image_url', 'error', 'input_image_url'}
    url, options = calls[0]
    assert url.endswith('/images/generations')
    assert options['json']['image'].startswith('data:image/jpeg;base64,')
    assert options['json']['prompt'] == '画猫'
    assert options['json']['size'] == '2048x2048'
    assert options['json']['model'] == 'test-model'
    assert submit(client, request_id='s' * 16).status_code == 202


def test_original_image_is_preserved_and_owner_only(runtime):
    client, rows, jobs, calls = runtime
    task = submit(client).json['item']
    input_url = task['input_image_url']
    assert client.get(input_url).status_code == 401
    assert client.get(input_url, headers={'Authorization': 'Bearer bob'}).status_code == 404
    response = client.get(input_url, headers={'Authorization': 'Bearer alice'})
    assert response.status_code == 200
    assert response.data == photo()
    assert response.content_type == 'image/png'
    assert response.headers['Cache-Control'] == 'private, no-store'
    assert submit(client).json['item']['input_image_url'] == input_url


def test_task_and_original_are_inserted_in_one_transaction(monkeypatch):
    statements = []
    class Cursor:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def execute(self, sql, params): statements.append((sql, params))
    class Connection:
        committed = False
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def cursor(self): return Cursor()
        def commit(self): self.committed = True
    connection = Connection()
    monkeypatch.setattr(service, '_connect', lambda: connection)
    original = photo()
    row = dict(id='a' * 32, user_id='alice', request_id='r' * 16,
               input_hash='b' * 64, prompt='画猫', model='model',
               _input_type='image/png', _input_content=original)
    service._insert(row)
    assert connection.committed
    assert len(statements) == 2
    assert 'miniprogram_image_generation_input' in statements[1][0]
    assert statements[1][1] == (row['id'], 'image/png', original)


def test_worker_failure_releases_slot(runtime, monkeypatch):
    client, rows, jobs, calls = runtime
    def fail(*args): raise RuntimeError('secret provider error')
    monkeypatch.setattr(service, 'generate_reference_image', fail)
    task = submit(client).json['item']
    fn, args = jobs.pop()
    fn(*args)
    assert rows[task['id']]['status'] == 'failed'
    assert 'secret' not in rows[task['id']]['error']
    for _ in range(4): assert service._slots.acquire(blocking=False)
    assert not service._slots.acquire(blocking=False)


def test_missing_configuration(runtime, monkeypatch):
    monkeypatch.setattr(service, 'get_image_config', lambda: {'api_key': ''})
    assert submit(runtime[0]).status_code == 503


def test_seedream_55_request_is_single_reference_generation(runtime, monkeypatch):
    client,rows,jobs,calls=runtime
    monkeypatch.setattr(service,'get_image_config',lambda:dict(api_key='test-key',model='doubao-seedream-5-5-261028',base_url='https://ark.test/api/v3'))
    submit(client)
    fn,args=jobs.pop();fn(*args)
    payload=calls[0][1]['json']
    assert payload['model']=='doubao-seedream-5-5-261028'
    assert payload['output_format']=='jpeg' and payload['response_format']=='b64_json'
    assert 'sequential_image_generation' not in payload and 'stream' not in payload
    assert not payload.get('layer_decomposition')


def test_reference_model_default_is_isolated_from_shared_ark_config(monkeypatch):
    monkeypatch.delenv('MINIPROGRAM_IMAGE_MODEL',raising=False)
    monkeypatch.delenv('MINIPROGRAM_IMAGE_API_KEY',raising=False)
    shared=dict(model='doubao-seedream-4-0-250828',api_key='test',base_url='https://ark.test/api/v3')
    monkeypatch.setattr(service,'get_ark_image_config',lambda:dict(shared))
    assert service.get_image_config()['model']=='doubao-seedream-5-5-261028'
    assert shared['model']=='doubao-seedream-4-0-250828'
    monkeypatch.setenv('MINIPROGRAM_IMAGE_API_KEY','new-test-key')
    assert service.get_image_config()['api_key']=='new-test-key'
    assert shared['api_key']=='test'
    monkeypatch.setenv('MINIPROGRAM_IMAGE_MODEL','doubao-seedream-4-0-250828')
    assert service.get_image_config()['model']=='doubao-seedream-4-0-250828'


def test_public_prompt_list_and_full_prompt_submission(runtime):
    client, rows, jobs, calls = runtime
    response = client.get(URL + '/prompts')
    assert response.status_code == 200
    body = response.json
    assert body['ok'] and body['prompt_limit'] == service.PROMPT_LIMIT
    assert [(p['id'], p['name']) for p in body['items']] == [('felt', '毛毡'), ('sketch', '素描')]
    for index, preset in enumerate(body['items']):
        assert 300 < len(preset['prompt']) <= body['prompt_limit']
        assert preset['prompt'].endswith('--ar 1:1')
        response = submit(client, prompt=preset['prompt'], request_id=str(index) * 16)
        assert response.status_code == 202
        fn, args = jobs.pop()
        fn(*args)
        assert calls[-1][1]['json']['prompt'] == preset['prompt']


def test_badge_route_and_idempotency(runtime, monkeypatch):
    client, rows, jobs, calls = runtime
    monkeypatch.delenv('CHENGWU_API_KEY', raising=False)
    presets = client.get(URL + '/prompts').json['badge_styles']
    assert [item['name'] for item in presets] == ['敦煌飞天', '招财猫', '喵系修行者', '毛孩子有脾气', '毛毡', '宠物拜年表情包']
    assert all(item['available'] for item in presets)
    monkeypatch.setitem(service.BADGE_STYLES, 'pending-test', {'name': '待配置', 'prompt': ''})
    unavailable = client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
        'image': (BytesIO(photo()), 'cat.png'), 'style': 'pending-test', 'request_id': 'r' * 16})
    assert unavailable.status_code == 503
    assert not jobs and not calls
    configured = client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
        'image': (BytesIO(photo()), 'cat.png'), 'style': presets[0]['id'], 'request_id': 'd' * 16})
    assert configured.status_code == 202
    fn, args = jobs.pop()
    fn(*args)
    assert calls[-1][1]['json']['prompt'] == service.BADGE_STYLES['dunhuang-apsaras']['prompt']
    assert calls[-1][1]['json']['model'] == service.BADGE_MODEL
    calls.clear()
    monkeypatch.setattr(service, 'BADGE_STYLES', {'new-style': {'name': '测试风格', 'prompt': '根据照片绘制徽章'}})
    assert client.get(URL + '/prompts').json['badge_styles'] == [{'id': 'new-style', 'name': '测试风格', 'available': True}]

    def badge_request(style):
        return client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
            'image': (BytesIO(photo()), 'cat.png'), 'style': style, 'request_id': 'r' * 16})
    assert badge_request('made-up').status_code == 400
    task = badge_request('new-style').json['item']
    assert task['status'] == 'pending'
    assert badge_request('new-style').json['item']['id'] == task['id']
    assert badge_request('korean-flat').status_code == 400
    assert submit(client, prompt='根据照片绘制徽章').status_code == 400
    assert len(jobs) == 1
    fn, args = jobs.pop()
    fn(*args)
    assert calls[0][1]['json']['model'] == 'doubao-seedream-5-5-261028'
    assert calls[0][1]['json']['prompt'] == '根据照片绘制徽章'
    assert rows[task['id']]['status'] == 'succeeded'


def test_old_badge_task_does_not_call_chengwu(runtime, monkeypatch):
    client, rows, jobs, calls = runtime
    task_id = 'a' * 32
    rows[task_id] = dict(id=task_id, user_id='alice', model=service.badge.MODEL,
                         status='generating', image_url=None, error=None)
    monkeypatch.setattr(service, '_advance_badge', lambda *args: pytest.fail('old provider called'))
    response = client.get(URL + '/' + task_id, headers={'Authorization': 'Bearer alice'})
    assert response.status_code == 200
    assert response.json['item']['status'] == 'generating'


def test_cat_cultivator_caption_is_selected_once_per_task(runtime, monkeypatch):
    client, rows, jobs, calls = runtime
    choices = []
    def choose(options):
        choices.append(1)
        return options[2]
    monkeypatch.setattr(service.secrets, 'choice', choose)
    def request():
        return client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
            'image': (BytesIO(photo()), 'cat.png'), 'style': 'cat-cultivator', 'request_id': 'c' * 16})
    first = request()
    assert first.status_code == 202
    assert request().json['item']['id'] == first.json['item']['id']
    assert len(choices) == 1 and len(jobs) == 1
    fn, args = jobs.pop()
    fn(*args)
    prompt = calls[0][1]['json']['prompt']
    assert '不争不抢，罐罐除外' in prompt and '{caption}' not in prompt
    assert calls[0][1]['json']['model'] == service.BADGE_MODEL


def test_pet_attitude_returns_static_transparent_pngs(runtime, monkeypatch):
    client, rows, jobs, calls = runtime
    builds = []
    monkeypatch.setattr(service.pet_emoji, 'build_prompt', lambda: builds.append(True) or service.pet_emoji.MARKER + '9动作')
    monkeypatch.setattr(service.pet_emoji, 'make_emoji', lambda _, **kwargs: [dict(caption='好耶', png=photo()) for _ in range(9)])
    uploaded = []
    def save(image, **kwargs):
        uploaded.append((image.filename, image.content_type, image.stream.read()))
        return {'item': {'url': '/images/' + image.filename}}
    monkeypatch.setattr(service, 'upload_moment_image', save)
    def request():
        return client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
            'image': (BytesIO(photo()), 'cat.png'), 'style': 'pet-attitude', 'request_id': 'l' * 16})
    first = request()
    assert first.status_code == 202
    assert request().json['item']['id'] == first.json['item']['id']
    assert len(builds) == 1 and len(jobs) == 1
    fn, args = jobs.pop()
    fn(*args)
    prompt = calls[0][1]['json']['prompt']
    assert prompt == service.pet_emoji.MARKER + '9动作'
    assert calls[0][1]['json']['model'] == service.BADGE_MODEL
    item = client.get(URL + '/' + first.json['item']['id'], headers={'Authorization': 'Bearer alice'}).json['item']
    assert len(item['emoji_items']) == 9
    assert len(uploaded) == 9
    assert all(name.startswith('emoji-') and not name.startswith('emoji-grid-') for name, _, _ in uploaded)
    assert item['emoji_items'][0]['png_url'].endswith('.png')
    assert item['emoji_items'][0]['gif_url'] == item['emoji_items'][0]['png_url']
    assert item['image_url'] is None
    assert all(content_type != 'image/gif' for _, content_type, _ in uploaded)


def test_old_emoji_sheet_url_is_not_returned():
    item = service._public({'id': '1' * 32, 'status': 'succeeded',
                            'prompt': service.pet_emoji.MARKER + 'prompt',
                            'image_url': '/api/miniprogram/moment-images/old-sheet',
                            'error': None, 'emoji_items_json': '[]'})
    assert item['image_url'] is None


def test_pet_attitude_failure_does_not_report_success(runtime, monkeypatch):
    client, rows, jobs, calls = runtime
    def fail(_, **kwargs):
        raise ValueError('model returned invalid captions')
    monkeypatch.setattr(service.pet_emoji, 'make_emoji', fail)
    response = client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
        'image': (BytesIO(photo()), 'cat.png'), 'style': 'pet-attitude', 'request_id': 'z' * 16})
    task_id = response.json['item']['id']
    fn, args = jobs.pop()
    fn(*args)
    item = client.get(URL + '/' + task_id, headers={'Authorization': 'Bearer alice'}).json['item']
    assert item['status'] == 'failed'
    assert 'emoji_items' not in item


def test_lucky_cat_uses_fixed_fortune_prompt(runtime, monkeypatch):
    client, rows, jobs, calls = runtime
    monkeypatch.setattr(service.secrets, 'choice', lambda _: pytest.fail('fixed prompt must not select a caption'))
    response = client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
        'image': (BytesIO(photo()), 'cat.png'), 'style': 'lucky-cat', 'request_id': 'f' * 16})
    assert response.status_code == 202
    fn, args = jobs.pop()
    fn(*args)
    prompt = calls[0][1]['json']['prompt']
    assert prompt == service.BADGE_STYLES['lucky-cat']['prompt']
    assert '好运连连' in prompt and '财源广进' in prompt
    assert calls[0][1]['json']['model'] == service.BADGE_MODEL


def test_felt_badge_uses_existing_prompt_preset(runtime):
    client, rows, jobs, calls = runtime
    response = client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
        'image': (BytesIO(photo()), 'cat.png'), 'style': 'felt', 'request_id': 'w' * 16})
    assert response.status_code == 202
    fn, args = jobs.pop()
    fn(*args)
    preset = next(item for item in service.PROMPTS if item['id'] == 'felt')
    assert calls[0][1]['json']['prompt'] == preset['prompt']
    assert calls[0][1]['json']['model'] == service.BADGE_MODEL


@pytest.mark.parametrize(('play', 'count'), [('voice', 2), ('ask', 1), ('reply', 1), ('feed', 2), ('taste', 2), ('picky', 2), ('decline', 2)])
def test_emoji_play_presets_return_clean_cutouts_and_reuse_request(runtime, monkeypatch, play, count):
    client, _, jobs, _ = runtime
    def post(mode):
        return client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
            'image': (BytesIO(photo()), 'pet.png'), 'style': 'pet-attitude',
            'play': mode, 'request_id': 'p' * 16})
    assert play in client.get(URL + '/prompts').json['emoji_plays']
    assert post('unknown').status_code == 400
    task = post(play).json['item']
    assert post(play).json['item']['id'] == task['id']
    assert post('feed' if play == 'voice' else 'voice').status_code == 400
    assert len(jobs) == 1
    monkeypatch.setattr(service.pet_emoji, '_remove_background', lambda tile: tile.convert('RGBA'))
    fn, args = jobs.pop()
    fn(*args)
    item = client.get(URL + '/' + task['id'], headers={'Authorization': 'Bearer alice'}).json['item']
    assert item['status'] == 'succeeded'
    assert len(item['emoji_items']) == count
    assert all({'png_url', 'caption', 'caption_suggestions'} <= set(tile) for tile in item['emoji_items'])
    if play in ('voice', 'ask', 'reply', 'decline'):
        assert all(len(tile['caption_suggestions']) >= 12 for tile in item['emoji_items'])
        assert all(tile['caption'] == tile['caption_suggestions'][0] for tile in item['emoji_items'])


def test_caption_option_passes_to_worker_and_is_idempotent(runtime, monkeypatch):
    client, _, jobs, _ = runtime
    def post(option, style='pet-attitude', play=None):
        data = {'image': (BytesIO(photo()), 'cat.png'), 'style': style, 'request_id': 'v' * 16}
        if option is not None:
            data['with_caption'] = option
        if play:
            data['play'] = play
        return client.post(URL, headers={'Authorization': 'Bearer alice'}, data=data)
    assert post('bad').status_code == 400
    assert post('false', style='lucky-cat').status_code == 400
    assert post('false', play='voice').status_code == 400
    created = post('false')
    assert created.status_code == 202
    assert post('false').json['item']['id'] == created.json['item']['id']
    assert post('true').status_code == 400
    assert post(None).status_code == 400
    seen = []
    def make_image(_, with_caption=True, reference_bytes=None):
        seen.append(with_caption)
        return [dict(caption='', png=photo()) for _ in range(9)]
    monkeypatch.setattr(service.pet_emoji, 'make_emoji', make_image)
    fn, args = jobs.pop()
    fn(*args)
    result = client.get(URL + '/' + created.json['item']['id'], headers={'Authorization': 'Bearer alice'}).json['item']
    assert result['status'] == 'succeeded' and seen == [False]
    assert len(result['emoji_items']) == 9
    assert all(item['caption'] == '' and item['png_url'] == item['gif_url'] for item in result['emoji_items'])


def test_play_selects_actions_only_when_creating_task(runtime, monkeypatch):
    client, _, jobs, _ = runtime
    choices = []
    def select(play):
        choices.append(play)
        return ('第一张动作', '第二张动作')
    monkeypatch.setattr(service.pet_emoji, 'choose_play_scenes', select)
    def post():
        return client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
            'image': (BytesIO(photo()), 'pet.png'), 'style': 'pet-attitude',
            'play': 'mischief', 'request_id': 'm' * 16})
    result = post()
    assert result.status_code == 202
    assert post().json['item']['id'] == result.json['item']['id']
    assert choices == ['mischief']
    assert '第一张动作' in jobs[0][1][0]['prompt']
    assert '第二张动作' in jobs[0][1][0]['prompt']



def test_chat_pair_scene_validation_and_idempotency(runtime):
    client, _, jobs, _ = runtime
    def post(scene, play='ask'):
        data = {'image': (BytesIO(photo()), 'pet.png'), 'style': 'pet-attitude',
                'play': play, 'request_id': 'h' * 16}
        if scene is not None:
            data['pair_scene'] = scene
        return client.post(URL, headers={'Authorization': 'Bearer alice'}, data=data)
    assert post('bad').status_code == 400
    assert post('box', 'voice').status_code == 400
    assert 'box' in client.get(URL + '/prompts').json['emoji_chat_scenes']
    created = post('box')
    assert created.status_code == 202
    assert post('box').json['item']['id'] == created.json['item']['id']
    assert post('toy').status_code == 400
    assert '棕色纸箱' in jobs[0][1][0]['prompt']



@pytest.mark.parametrize('problem', [service.pet_emoji.GeneratedTextError, service.pet_emoji.GeneratedIdentityError])
@pytest.mark.parametrize('always_text', [False, True])
def test_emoji_with_generated_text_retries_once(runtime, monkeypatch, always_text, problem):
    client, _, jobs, calls = runtime
    attempts = []
    def make_image(_, **kwargs):
        attempts.append(True)
        if always_text or len(attempts) == 1:
            raise problem('unexpected image quality issue')
        return [dict(caption='好耶', png=photo()) for _ in range(9)]
    monkeypatch.setattr(service.pet_emoji, 'make_emoji', make_image)
    response = client.post(URL, headers={'Authorization': 'Bearer alice'}, data={
        'image': (BytesIO(photo()), 'cat.png'), 'style': 'pet-attitude', 'request_id': 'n' * 16})
    task_id = response.json['item']['id']
    fn, args = jobs.pop()
    fn(*args)
    result = client.get(URL + '/' + task_id, headers={'Authorization': 'Bearer alice'}).json['item']
    assert len(attempts) == 2 and len(calls) == 2
    assert result['status'] == ('failed' if always_text else 'succeeded')
    if always_text:
        assert 'emoji_items' not in result
