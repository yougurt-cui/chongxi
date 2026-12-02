"""Nine-panel pet emoji generation, using the existing image task worker."""
import json
import os
import secrets
import threading
from io import BytesIO
from pathlib import Path
from functools import lru_cache

import numpy as np

from PIL import Image, ImageDraw, ImageFont

from app_config import get_qwen_config

ROOT = Path(__file__).resolve().parent
LIBRARY = json.loads((ROOT / 'pet_emoji_library.json').read_text(encoding='utf-8'))
PROMPT = (ROOT / 'pet_emoji_prompt.txt').read_text(encoding='utf-8')
MARKER = '【宠物表情九宫格】'

_SEGMENT_LOCK = threading.Lock()


def build_prompt():
    rng = secrets.SystemRandom()
    selected = rng.sample(list(LIBRARY), 9)
    actions = '\n'.join(
        f'{i + 1}. 情绪：{name}；'
        f'表情和构图：{LIBRARY[name]["visual_direction"]}'
        for i, name in enumerate(selected)
    )
    return MARKER + PROMPT.replace('{{creative_items}}', actions)


def _font(size):
    candidates = [os.getenv('PET_EMOJI_FONT_PATH'), str(ROOT / 'assets/fonts/ZCOOLKuaiLe-Regular.ttf'),
                  '/usr/share/fonts/wqy-microhei/wqy-microhei.ttc',
                  '/usr/share/fonts/google-droid/DroidSansFallback.ttf', '/System/Library/Fonts/PingFang.ttc']
    for path in candidates:
        if path and os.path.isfile(path):
            return ImageFont.truetype(path, size)
    raise RuntimeError('未配置可用的中文字体')


def _match_sheet(sheet):
    """Match all nine panels in one vision request, validating every result."""
    from services.miniprogram_pet_image_service import vision_json
    cfg = get_qwen_config({'model': os.getenv('QWEN_VISION_MODEL') or 'qwen3-vl-plus'})
    if not cfg.get('api_key'):
        raise RuntimeError('未配置表情识别模型')
    # Bound prompt size as the library grows while allowing every phrase to be sampled.
    rng = secrets.SystemRandom()
    captions = {name: rng.sample(item['captions'], min(12, len(item['captions'])))
                for name, item in LIBRARY.items()}
    prompt = (
        '图片是严格的3×3九宫格，按从左到右、从上到下编号1到9。'
        '逐格观察实际动作和神态，从候选库为每格选择一个最匹配的分类及该分类中1至3条合适文案。'
        '只返回JSON对象，格式为{"items":[{"index":1,"category":"分类","captions":["文案"]}]}，'
        '必须返回1至9每个编号各一次，不得编造分类或文案。'
        '候选库：'
        + json.dumps(captions, ensure_ascii=False)
    )
    image = sheet.copy()
    image.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
    data = BytesIO()
    image.save(data, 'JPEG', quality=88)
    result, _ = vision_json(data.getvalue(), cfg, prompt, timeout=60.0, max_retries=0,
                            completion_options={'max_tokens': 2200})
    entries = result.get('items')
    if not isinstance(entries, list) or len(entries) != 9:
        raise ValueError('表情文案识别不完整')
    by_index = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('表情文案识别格式错误')
        index = entry.get('index')
        category = entry.get('category')
        choices = entry.get('captions')
        if type(index) is not int or index not in range(1, 10) or index in by_index:
            raise ValueError('表情文案序号错误')
        if not isinstance(category, str) or category not in LIBRARY or not isinstance(choices, list):
            raise ValueError('表情文案分类错误')
        allowed = set(captions[category])
        options = list(dict.fromkeys(v for v in choices if isinstance(v, str) and v in allowed))
        if not options:
            raise ValueError('表情文案识别失败')
        by_index[index] = (category, options)
    used = set()
    matches = []
    for index in range(1, 10):
        category, options = by_index[index]
        caption = rng.choice([v for v in options if v not in used] or options)
        used.add(caption)
        matches.append((caption, category))
    return matches


@lru_cache(maxsize=1)
def _segmentation_session():
    import onnxruntime as ort
    options = ort.SessionOptions()
    options.intra_op_num_threads = 1
    options.inter_op_num_threads = 1
    return ort.InferenceSession(str(ROOT / 'assets/models/u2netp.onnx'),
                                sess_options=options, providers=['CPUExecutionProvider'])


def _remove_background(tile):
    """Produce an RGBA cutout using the bundled U²-Net lightweight model."""
    image = tile.convert('RGB')
    array = np.asarray(image.resize((320, 320), Image.Resampling.LANCZOS), dtype=np.float32)
    array /= max(float(array.max()), 1.0)
    array = (array - np.array([.485, .456, .406], dtype=np.float32)) / np.array([.229, .224, .225], dtype=np.float32)
    tensor = np.transpose(array, (2, 0, 1))[None, ...].astype(np.float32)
    # Only one inference at a time keeps memory use bounded on the production host.
    with _SEGMENT_LOCK:
        session = _segmentation_session()
        result = session.run(None, {session.get_inputs()[0].name: tensor})[0]
    mask = np.squeeze(result).astype(np.float32)
    minimum, maximum = float(mask.min()), float(mask.max())
    if not np.isfinite(mask).all() or maximum - minimum < 1e-6:
        raise ValueError('无法识别宠物主体')
    mask = np.clip((mask - minimum) / (maximum - minimum) * 255, 0, 255).astype(np.uint8)
    alpha = Image.fromarray(mask, 'L').resize(image.size, Image.Resampling.LANCZOS)
    alpha = alpha.point(lambda value: 0 if value < 16 else value)
    output = image.convert('RGBA')
    output.putalpha(alpha)
    return output


def _frame(tile, caption):
    """Render a static, transparent cutout with a restrained warm accent."""
    subject = _remove_background(tile)
    bbox = subject.getchannel('A').point(lambda value: 255 if value >= 80 else 0).getbbox()
    if not bbox:
        raise ValueError('无法识别宠物主体')
    subject = subject.crop(bbox)
    subject.thumbnail((250, 235), Image.Resampling.LANCZOS)
    canvas = Image.new('RGBA', (320, 320), (0, 0, 0, 0))
    canvas.alpha_composite(subject, ((320 - subject.width) // 2, 252 - subject.height))
    draw = ImageDraw.Draw(canvas)
    draw.polygon([(32, 64), (53, 78), (46, 83), (29, 75)], fill='#edae00')
    draw.polygon([(56, 45), (63, 68), (56, 70), (47, 49)], fill='#edae00')
    size = 43
    font = _font(size)
    while draw.textlength(caption, font=font) > 274 and size > 16:
        size -= 2
        font = _font(size)
    draw.text((160, 281), caption, font=font, anchor='mm', fill='#4b2a1b',
              stroke_width=2, stroke_fill='white')
    return canvas


def make_emoji(sheet_bytes):
    with Image.open(BytesIO(sheet_bytes)) as image:
        sheet = image.convert('RGB')
    if min(sheet.size) < 96 or max(sheet.size) / min(sheet.size) > 1.1:
        raise ValueError('表情九宫格尺寸异常')
    matches = _match_sheet(sheet)
    items = []
    for i in range(9):
        row, col = divmod(i, 3)
        w, h = sheet.size
        tile = sheet.crop((round(col*w/3), round(row*h/3), round((col+1)*w/3), round((row+1)*h/3)))
        tile.thumbnail((420, 420), Image.Resampling.LANCZOS)
        caption, _category = matches[i]
        png = BytesIO()
        _frame(tile, caption).save(png, 'PNG')
        items.append({'caption': caption, 'png': png.getvalue()})
    return items


def make_grid(items):
    """Build the public nine-panel preview with the same transparent assets."""
    if len(items) != 9:
        raise ValueError('表情数量异常')
    grid = Image.new('RGBA', (960, 960), (0, 0, 0, 0))
    for index, item in enumerate(items):
        with Image.open(BytesIO(item['png'])) as im:
            grid.alpha_composite(im.convert('RGBA'), ((index % 3) * 320, (index // 3) * 320))
    result = BytesIO()
    grid.save(result, 'PNG')
    return result.getvalue()
