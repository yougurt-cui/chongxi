"""Nine-panel pet emoji generation, using the existing image task worker."""
import json
import math
import os
import secrets
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app_config import get_qwen_config

ROOT = Path(__file__).resolve().parent
LIBRARY = json.loads((ROOT / 'pet_emoji_library.json').read_text(encoding='utf-8'))
PROMPT = (ROOT / 'pet_emoji_prompt.txt').read_text(encoding='utf-8')
MARKER = '【宠物表情九宫格】'


def build_prompt():
    rng = secrets.SystemRandom()
    selected = rng.sample(list(LIBRARY), 9)
    actions = '\n'.join(f'{i + 1}. {rng.choice(LIBRARY[name]["actions"])}' for i, name in enumerate(selected))
    return MARKER + PROMPT.replace('{{creative_items}}', actions)


def _font(size):
    candidates = [os.getenv('PET_EMOJI_FONT_PATH'), '/usr/share/fonts/wqy-microhei/wqy-microhei.ttc',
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
    captions = {name: item['captions'] for name, item in LIBRARY.items()}
    prompt = (
        '图片是严格的3×3九宫格，按从左到右、从上到下编号1到9。'
        '逐格观察实际动作和神态，从候选库为每格选择一个最匹配的分类及该分类中1至3条合适文案。'
        '只返回JSON对象，格式为{"items":[{"index":1,"category":"分类","captions":["文案"]}]}，'
        '必须返回1至9每个编号各一次，不得编造分类或文案。候选库：'
        + json.dumps(captions, ensure_ascii=False)
    )
    image = sheet.copy()
    image.thumbnail((1536, 1536), Image.Resampling.LANCZOS)
    data = BytesIO()
    image.save(data, 'JPEG', quality=88)
    result, _ = vision_json(data.getvalue(), cfg, prompt, timeout=60.0, max_retries=0,
                            completion_options={'max_tokens': 1400})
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
        allowed = set(LIBRARY[category]['captions'])
        options = list(dict.fromkeys(v for v in choices if isinstance(v, str) and v in allowed))
        if not options:
            raise ValueError('表情文案识别失败')
        by_index[index] = (category, options)
    rng = secrets.SystemRandom()
    used = set()
    matches = []
    for index in range(1, 10):
        category, options = by_index[index]
        caption = rng.choice([v for v in options if v not in used] or options)
        used.add(caption)
        matches.append((caption, rng.choice(LIBRARY[category]['motions'])))
    return matches


def _frame(tile, caption, motion='none', phase=0):
    canvas = Image.new('RGB', (320, 320), '#f5f2ef')
    zoom = 1 + .06 * (1 - math.cos(phase)) if motion == 'zoom' else 1
    side = round(278 * zoom)
    image = tile.resize((side, side), Image.Resampling.LANCZOS)
    dx = round(6 * math.sin(phase * 3)) if motion == 'shake' else 0
    dy = -round(10 * abs(math.sin(phase))) if motion == 'bounce' else 0
    canvas.paste(image, ((320 - side) // 2 + dx, 2 + (278 - side) // 2 + dy))
    draw = ImageDraw.Draw(canvas)
    size = 38
    font = _font(size)
    while draw.textlength(caption, font=font) > 296 and size > 12:
        size -= 2
        font = _font(size)
    draw.text((160, 292), caption, font=font, anchor='mm', fill='black', stroke_width=3, stroke_fill='white')
    return canvas


def make_emoji(sheet_bytes):
    with Image.open(BytesIO(sheet_bytes)) as image:
        sheet = image.convert('RGB')
    if min(sheet.size) < 96 or max(sheet.size) / min(sheet.size) > 1.1:
        raise ValueError('表情九宫格尺寸异常')
    matches = _match_sheet(sheet)
    items = []
    for i in range(9):
        row, col = divmod(i, 3); w, h = sheet.size
        tile = sheet.crop((round(col*w/3), round(row*h/3), round((col+1)*w/3), round((row+1)*h/3)))
        caption, motion = matches[i]
        png = BytesIO(); _frame(tile, caption).save(png, 'PNG')
        frames = [_frame(tile, caption, motion, 2*math.pi*j/24) for j in range(24)]
        gif = BytesIO(); frames[0].save(gif, 'GIF', save_all=True, append_images=frames[1:], duration=80, loop=0, disposal=2)
        items.append({'caption': caption, 'png': png.getvalue(), 'gif': gif.getvalue()})
    return items
