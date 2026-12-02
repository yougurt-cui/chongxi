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
    canvas = Image.new('RGB', (320, 320), 'white')
    zoom = 1 + .06 * (1 - math.cos(phase)) if motion == 'zoom' else 1
    # Cover the entire frame, including during motion; no contrasting square mat.
    side = round(340 * zoom)
    image = tile.resize((side, side), Image.Resampling.LANCZOS)
    dx = round(6 * math.sin(phase * 3)) if motion == 'shake' else 0
    dy = -round(10 * abs(math.sin(phase))) if motion == 'bounce' else 0
    canvas.paste(image, ((320 - side) // 2 + dx, (320 - side) // 2 + dy))
    draw = ImageDraw.Draw(canvas)
    if caption in LIBRARY['愤怒']['captions']:
        draw.line([(15, 34), (27, 43), (17, 49), (31, 57)], fill='#e76558', width=4)
    elif caption in LIBRARY['开心']['captions'] or caption in LIBRARY['得意']['captions']:
        draw.line([(12, 32), (29, 42)], fill='#f5a64b', width=4)
        draw.line([(16, 54), (32, 57)], fill='#f5a64b', width=4)
        draw.line([(308, 32), (291, 42)], fill='#f5a64b', width=4)
        draw.line([(304, 54), (288, 57)], fill='#f5a64b', width=4)
    # Small alternating tilts keep captions lively without changing their text.
    size = 46
    font = _font(size)
    while sum(draw.textlength(ch, font=font) for ch in caption) > 270 and size > 16:
        size -= 2
        font = _font(size)
    widths = [round(draw.textlength(ch, font=font)) for ch in caption]
    x = (320 - sum(widths)) // 2
    for index, (ch, width) in enumerate(zip(caption, widths)):
        layer = Image.new('RGBA', (size * 3, size * 3), (0, 0, 0, 0))
        pen = ImageDraw.Draw(layer)
        center = (size * 3 // 2, size * 3 // 2)
        pen.text(center, ch, font=font, anchor='mm', fill='black', stroke_width=3, stroke_fill='white')
        pen.text(center, ch, font=font, anchor='mm', fill='black', stroke_width=1, stroke_fill='black')
        layer = layer.rotate((-2, 1, -1, 2)[index % 4], Image.Resampling.BICUBIC)
        cx = x + width // 2
        cy = 282 + (-2, 1, -1, 2)[index % 4]
        canvas.paste(layer, (cx - layer.width // 2, cy - layer.height // 2), layer)
        x += width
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
        png = BytesIO(); _frame(tile, caption, motion).save(png, 'PNG')
        frames = [_frame(tile, caption, motion, 2*math.pi*j/24) for j in range(24)]
        gif = BytesIO(); frames[0].save(gif, 'GIF', save_all=True, append_images=frames[1:], duration=80, loop=0, disposal=2)
        items.append({'caption': caption, 'png': png.getvalue(), 'gif': gif.getvalue()})
    return items
