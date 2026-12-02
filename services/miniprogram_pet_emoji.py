"""Nine-panel pet emoji generation, using the existing image task worker."""
import json
import math
import os
import secrets
import unicodedata
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from app_config import get_qwen_config

ROOT = Path(__file__).resolve().parent
LIBRARY = json.loads((ROOT / 'pet_emoji_library.json').read_text(encoding='utf-8'))
PROMPT = (ROOT / 'pet_emoji_prompt.txt').read_text(encoding='utf-8')
MARKER = '【宠物表情九宫格】'

# Only animate features whose motion makes sense for the recognized emotion.
LOCAL_FEATURES = {
    '回应': 'paw', '愤怒': 'paw', '开心': 'mouth',
    '亲昵': 'paw',
}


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


def _validate_local(value, category):
    """Accept only small, fully visible, high-confidence tile-relative regions."""
    if not isinstance(value, dict) or value.get('confidence') != 'high':
        return None
    kind = value.get('kind')
    if kind != 'mouth' and (kind != 'paw' or LOCAL_FEATURES.get(category) != 'paw'):
        return None
    box = value.get('box')
    if (not isinstance(box, list) or len(box) != 4
            or any(type(v) is not int or not 0 <= v <= 1000 for v in box)):
        return None
    x1, y1, x2, y2 = box
    if not (30 <= x2 - x1 <= 450 and 30 <= y2 - y1 <= 350):
        return None
    # Edge-clipped body parts cannot be deformed safely.
    if x1 < 30 or y1 < 30 or x2 > 970 or y2 > 970:
        return None
    return {'kind': kind, 'box': box}


def _animate_local(tile, local, phase, mouth_openness=None):
    """Apply a subtle, smoothly blended local mesh warp to a visible feature."""
    if not local:
        return tile
    strength = (mouth_openness if local['kind'] == 'mouth' and mouth_openness is not None
                else math.sin(phase))
    if abs(strength) < 1e-6:
        return tile
    width, height = tile.size
    x1, y1, x2, y2 = local['box']
    cx, cy = (x1 + x2) * width / 2000, (y1 + y2) * height / 2000
    rx, ry = (x2 - x1) * width / 2000, (y2 - y1) * height / 2000

    def source(x, y):
        nx, ny = (x - cx) / max(rx, 1), (y - cy) / max(ry, 1)
        # Compact support keeps every point outside the feature unchanged.
        weight = max(0.0, 1.0 - (nx * nx + ny * ny) / 2.25) ** 2
        if local['kind'] == 'paw':
            # A small sideways tip, anchored near the base of the paw.
            return (x - strength * rx * .18 * (0.7 - ny * .3) * weight, y)
        # Stretch/compress existing mouth pixels; this is not synthesized speech.
        return (x, y - strength * (y - cy) * .26 * weight)

    # Restrict work to the affected area, with one pixel of unchanged margin.
    left = max(0, math.floor(cx - 1.5 * rx) - 1)
    top = max(0, math.floor(cy - 1.5 * ry) - 1)
    right = min(width, math.ceil(cx + 1.5 * rx) + 1)
    bottom = min(height, math.ceil(cy + 1.5 * ry) + 1)
    patch = tile.crop((left, top, right, bottom))
    pw, ph = patch.size
    step = max(2, min(width, height) // 48)
    xs = list(range(0, pw, step)) + [pw]
    ys = list(range(0, ph, step)) + [ph]

    def patch_source(x, y):
        sx, sy = source(left + x, top + y)
        return sx - left, sy - top

    mesh = []
    for y0, y1 in zip(ys, ys[1:]):
        for x0, x1 in zip(xs, xs[1:]):
            quad = (*patch_source(x0, y0), *patch_source(x0, y1),
                    *patch_source(x1, y1), *patch_source(x1, y0))
            mesh.append(((x0, y0, x1, y1), quad))
    result = tile.copy()
    result.paste(patch.transform(patch.size, Image.Transform.MESH, mesh, Image.Resampling.BICUBIC), (left, top))
    return result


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
        '为适合局部动画的格子可额外给出local字段，格式为'
        '{"kind":"paw或mouth","box":[左,上,右,下],"confidence":"high"}。'
        '每格优先标出清晰、完整可见的嘴部，供无声说话动画使用；'
        '嘴部不清楚时，回应、愤怒、亲昵可标出一只完整可见的前爪。'
        'box为该格内部的坐标，左上角[0,0]、右下角[1000,1000]，仅框住目标部位。'
        '看不清、被遮挡、超出格子或不确定时local返回null，不要猜测。候选库：'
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
        by_index[index] = (category, options, _validate_local(entry.get('local'), category))
    used = set()
    matches = []
    for index in range(1, 10):
        category, options, local = by_index[index]
        caption = rng.choice([v for v in options if v not in used] or options)
        used.add(caption)
        matches.append((caption, rng.choice(LIBRARY[category]['motions']), local, category))
    return matches


def _frame(tile, caption, motion='none', phase=0, local=None, category=None, mouth_openness=None):
    canvas = Image.new('RGB', (320, 320), 'white')
    zoom = 1 + .06 * (1 - math.cos(phase)) if motion == 'zoom' else 1
    # Cover the entire frame, including during motion; no contrasting square mat.
    side = round(340 * zoom)
    image = tile.resize((side, side), Image.Resampling.LANCZOS)
    image = _animate_local(image, local, phase, mouth_openness)
    dx = round(6 * math.sin(phase * 3)) if motion == 'shake' else 0
    dy = -round(10 * abs(math.sin(phase))) if motion == 'bounce' else 0
    canvas.paste(image, ((320 - side) // 2 + dx, (320 - side) // 2 + dy))
    draw = ImageDraw.Draw(canvas)
    if category == '愤怒':
        draw.line([(15, 34), (27, 43), (17, 49), (31, 57)], fill='#e76558', width=4)
    elif category in ('开心', '得意'):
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


def _speech_envelope(caption):
    """Approximate a speaking beat per CJK character or Latin/digit run.

    Punctuation adds a pause, and the final rest makes looping less abrupt.
    No audio or phoneme-level lip sync is implied.
    """
    beats = []
    in_ascii_word = False
    for char in caption:
        category = unicodedata.category(char)
        if category[0] in ('P', 'Z'):
            if beats and beats[-1] != 'pause':
                beats.append('pause')
            in_ascii_word = False
        elif char.isascii() and char.isalnum():
            if not in_ascii_word:
                beats.append('word')
            in_ascii_word = True
        elif category[0] in ('L', 'N'):
            beats.append('word')
            in_ascii_word = False
    if not any(beat == 'word' for beat in beats):
        return []
    result = []
    for beat in beats:
        result.extend((0.0, 0.65, 1.0, 0.65, 0.15) if beat == 'word' else (0.0, 0.0))
    result.extend((0.0, 0.0, 0.0))
    return result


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
        tile.thumbnail((420, 420), Image.Resampling.LANCZOS)
        caption, motion, local, category = matches[i]
        png = BytesIO(); _frame(tile, caption, motion, category=category).save(png, 'PNG')
        envelope = _speech_envelope(caption) if local and local['kind'] == 'mouth' else []
        count = len(envelope) if envelope else 24
        frames = [_frame(tile, caption, motion, 2 * math.pi * j / count, local, category,
                         envelope[j] if envelope else None) for j in range(count)]
        gif = BytesIO(); frames[0].save(gif, 'GIF', save_all=True, append_images=frames[1:], duration=80, loop=0, disposal=2)
        items.append({'caption': caption, 'png': png.getvalue(), 'gif': gif.getvalue()})
    return items
