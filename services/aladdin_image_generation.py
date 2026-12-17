"""Aladdin image editing with a private uploaded reference photo."""
import base64
from io import BytesIO
from urllib.parse import urlsplit

import requests
from PIL import Image

MAX_RESULT_BYTES = 10 * 1024 * 1024


def generate(content, prompt, *, base_url, api_key, model):
    if not content or not all(isinstance(v, str) and v.strip() for v in (prompt, base_url, api_key, model)):
        raise ValueError('阿拉丁生图配置不完整')
    root = base_url.rstrip('/')
    endpoint = root + ('/images/edits' if root.endswith('/v1') else '/v1/images/edits')
    with Image.open(BytesIO(content)) as source:
        reference = BytesIO()
        source.convert('RGB').save(reference, 'PNG')
    with requests.post(endpoint, headers={'Authorization': f'Bearer {api_key}'},
                       data={'model': model, 'prompt': prompt, 'n': '1', 'size': '1024x1024'},
                       files={'image': ('pet.png', reference.getvalue(), 'image/png')},
                       timeout=(10, 600), allow_redirects=False) as response:
        response.raise_for_status()
        result = response.json()
    items = result.get('data') or []
    encoded = items[0].get('b64_json') if items and isinstance(items[0], dict) else None
    if isinstance(encoded, str):
        if len(encoded) > 4 * MAX_RESULT_BYTES // 3 + 4:
            raise ValueError('阿拉丁返回的图片过大')
        binary = base64.b64decode(encoded, validate=True)
    else:
        url = items[0].get('url') if items and isinstance(items[0], dict) else None
        if not isinstance(url, str):
            raise ValueError('阿拉丁未返回图片')
        parsed = urlsplit(url)
        if (parsed.scheme != 'https' or parsed.hostname != 'img.iooiooi.us'
                or parsed.username or parsed.password or parsed.port not in (None, 443)):
            raise ValueError('阿拉丁图片地址不受信任')
        with requests.get(url, timeout=(10, 60), stream=True, allow_redirects=False) as response:
            response.raise_for_status()
            if response.status_code != 200:
                raise ValueError('阿拉丁图片下载失败')
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > MAX_RESULT_BYTES:
                    raise ValueError('阿拉丁返回的图片过大')
            binary = bytes(data)
    if not binary or len(binary) > MAX_RESULT_BYTES:
        raise ValueError('阿拉丁返回的图片为空或过大')
    with Image.open(BytesIO(binary)) as img:
        if img.width * img.height > 16777216:
            raise ValueError('阿拉丁返回的图片尺寸异常')
        output = BytesIO()
        img.convert('RGB').save(output, 'JPEG', quality=94)
    if output.tell() > MAX_RESULT_BYTES:
        raise ValueError('处理后的图片过大')
    return output.getvalue()
