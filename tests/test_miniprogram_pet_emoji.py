from io import BytesIO
from PIL import Image, ImageDraw
import pytest
from services import miniprogram_pet_emoji as emoji


def test_prompt_contains_nine_different_creative_actions():
    prompt = emoji.build_prompt()
    assert prompt.startswith(emoji.MARKER)
    assert '{{creative_items}}' not in prompt
    assert all(f'{number}.' in prompt for number in range(1, 10))
    assert '禁止任何文字' in prompt
    assert '漫画式局部夸张' in prompt
    assert prompt.count('表情和构图：') == 9
    assert all(item.get('visual_direction') for item in emoji.LIBRARY.values())


def test_nine_emoji_outputs_include_static_and_animated(monkeypatch):
    monkeypatch.setattr(emoji, '_match_sheet', lambda sheet: [('好耶', 'bounce')] * 9)
    source = BytesIO()
    grid = Image.new('RGB', (300, 300), 'orange')
    for y in range(0, 300, 100):
        for x in range(0, 300, 100):
            ImageDraw.Draw(grid).rectangle((x + 24, y + 20, x + 70, y + 76), fill='blue')
    grid.save(source, 'JPEG')
    results = emoji.make_emoji(source.getvalue())
    assert len(results) == 9
    for item in results:
        with Image.open(BytesIO(item['png'])) as png:
            assert png.format == 'PNG' and png.size == (320, 320)
        with Image.open(BytesIO(item['gif'])) as gif:
            assert gif.format == 'GIF' and gif.n_frames > 1


def test_single_vision_call_matches_each_panel(monkeypatch):
    from services import miniprogram_pet_image_service as vision
    calls = []
    monkeypatch.setattr(emoji, 'get_qwen_config', lambda _: {'api_key': 'test'})
    def recognize(content, cfg, prompt, **kwargs):
        calls.append(content)
        return {'items': [{'index': i, 'category': '开心', 'captions': ['好耶']} for i in range(9, 0, -1)]}, 'test'
    monkeypatch.setattr(vision, 'vision_json', recognize)
    matches = emoji._match_sheet(Image.new('RGB', (300, 300), 'white'))
    assert len(calls) == 1
    assert len(matches) == 9
    assert all(caption == '好耶' for caption, motion in matches)


@pytest.mark.parametrize('items', [
    [],
    [{'index': 1, 'category': '开心', 'captions': ['好耶']}] * 9,
    [{'index': i, 'category': '开心', 'captions': ['不在词库']} for i in range(1, 10)],
])
def test_incomplete_or_invalid_batch_is_rejected(monkeypatch, items):
    from services import miniprogram_pet_image_service as vision
    monkeypatch.setattr(emoji, 'get_qwen_config', lambda _: {'api_key': 'test'})
    monkeypatch.setattr(vision, 'vision_json', lambda *args, **kwargs: ({'items': items}, 'test'))
    with pytest.raises(ValueError):
        emoji._match_sheet(Image.new('RGB', (300, 300), 'white'))


def test_bad_grid_rejected():
    source = BytesIO()
    Image.new('RGB', (300, 100), 'orange').save(source, 'JPEG')
    with pytest.raises(ValueError):
        emoji.make_emoji(source.getvalue())


def test_bundled_font_covers_caption_library(monkeypatch):
    monkeypatch.delenv('PET_EMOJI_FONT_PATH', raising=False)
    font = emoji._font(46)
    assert str(font.path).endswith('ZCOOLKuaiLe-Regular.ttf')
    missing = bytes(font.getmask('\U0010ffff'))
    for category in emoji.LIBRARY.values():
        for caption in category['captions']:
            for char in caption:
                assert bytes(font.getmask(char)) != missing, char
