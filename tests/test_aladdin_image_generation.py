import base64
from io import BytesIO
from unittest.mock import patch

from PIL import Image

from services import aladdin_image_generation
from services import miniprogram_image_generation_service as generation
from services.miniprogram_passcode_prompts import PASSCODE_MARKER


def test_reference_prompt_and_endpoint():
    image = BytesIO()
    Image.new('RGB', (8, 8), 'red').save(image, 'PNG')

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def raise_for_status(self): pass
        def json(self): return {'data': [{'b64_json': base64.b64encode(image.getvalue()).decode()}]}

    with patch.object(aladdin_image_generation.requests, 'post', return_value=Response()) as post:
        result = aladdin_image_generation.generate(image.getvalue(), '系统生成的提示词', base_url='https://example.test/v1',
                                                    api_key='test-key', model='image-model')
    args, kwargs = post.call_args
    assert args[0] == 'https://example.test/v1/images/edits'
    assert kwargs['data'] == {'model': 'image-model', 'prompt': '系统生成的提示词', 'n': '1', 'size': '1024x1024'}
    assert kwargs['files']['image'][2] == 'image/png'
    assert Image.open(BytesIO(result)).format == 'JPEG'


def test_url_response_rejects_untrusted_hosts():
    image = BytesIO()
    Image.new('RGB', (8, 8), 'red').save(image, 'PNG')

    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def raise_for_status(self): pass
        def json(self): return {'data': [{'url': 'https://untrusted.example/image.png'}]}

    import pytest
    with patch.object(aladdin_image_generation.requests, 'post', return_value=Response()):
        with pytest.raises(ValueError, match='不受信任'):
            aladdin_image_generation.generate(image.getvalue(), 'prompt', base_url='https://example.test', api_key='x', model='x')


def test_url_response_downloads_trusted_result():
    image = BytesIO()
    Image.new('RGB', (8, 8), 'red').save(image, 'PNG')

    class Response:
        status_code = 200
        def __enter__(self): return self
        def __exit__(self, *args): return False
        def raise_for_status(self): pass
        def json(self): return {'data': [{'url': 'https://img.iooiooi.us/result.png'}]}
        def iter_content(self, _size): return iter([image.getvalue()])

    with patch.object(aladdin_image_generation.requests, 'post', return_value=Response()), \
         patch.object(aladdin_image_generation.requests, 'get', return_value=Response()) as get:
        result = aladdin_image_generation.generate(image.getvalue(), 'prompt', base_url='https://example.test/v1', api_key='x', model='x')
    assert get.call_args.kwargs['allow_redirects'] is False
    assert Image.open(BytesIO(result)).format == 'JPEG'


def test_passcode_worker_sends_reference_and_compiled_prompt():
    from types import SimpleNamespace
    row = {'id': 'a' * 32, 'user_id': 'u1', 'prompt': PASSCODE_MARKER + '系统生成的主题提示词'}
    config = {'provider': 'aladdin', 'base_url': 'https://aladdinapi.top/v1',
              'api_key': 'test', 'model': 'gpt-image-2.6-sunburst'}
    with patch.object(generation, '_update') as update, \
         patch.object(generation, '_slots', SimpleNamespace(release=lambda: None)), \
         patch.object(generation, 'upload_moment_image', return_value={'item': {'url': '/saved'}}), \
         patch.object(aladdin_image_generation, 'generate', return_value=b'image') as generate:
        generation._run(row, b'pet-reference', config)
    generate.assert_called_once_with(b'pet-reference', '系统生成的主题提示词',
                                     base_url=config['base_url'], api_key='test', model=config['model'])
    assert update.call_args.kwargs['image_url'] == '/saved'
