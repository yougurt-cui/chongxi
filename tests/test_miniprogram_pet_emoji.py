from io import BytesIO
import json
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
    monkeypatch.setattr(emoji, '_match_sheet', lambda sheet: [('好耶', 'bounce', None, '开心')] * 9)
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
        choices = json.loads(prompt.split('候选库：', 1)[1])
        assert all(len(options) <= 12 for options in choices.values())
        chosen = choices['开心'][0]
        return {'items': [{'index': i, 'category': '开心', 'captions': [chosen],
                           'local': {'kind': 'mouth', 'box': [300, 300, 600, 500], 'confidence': 'high'}}
                          for i in range(9, 0, -1)]}, 'test'
    monkeypatch.setattr(vision, 'vision_json', recognize)
    matches = emoji._match_sheet(Image.new('RGB', (300, 300), 'white'))
    assert len(calls) == 1
    assert len(matches) == 9
    assert all(caption in emoji.LIBRARY['开心']['captions'] and local['kind'] == 'mouth'
               for caption, motion, local, category in matches)


@pytest.mark.parametrize('items', [
    [],
    [{'index': 1, 'category': '开心', 'captions': ['不在词库']}] * 9,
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


def test_local_feature_must_match_emotion_and_be_confident():
    candidate = {'kind': 'paw', 'box': [200, 200, 400, 400], 'confidence': 'high'}
    assert emoji._validate_local(candidate, '回应') == {'kind': 'paw', 'box': [200, 200, 400, 400]}
    assert emoji._validate_local(candidate, '开心') is None
    assert emoji._validate_local({**candidate, 'confidence': 'low'}, '回应') is None
    assert emoji._validate_local({**candidate, 'box': [0, 200, 400, 400]}, '回应') is None
    assert emoji._validate_local({**candidate, 'box': [200, 200, 900, 900]}, '回应') is None


@pytest.mark.parametrize('kind', ['paw', 'mouth'])
def test_local_animation_changes_only_near_selected_feature(kind):
    image = Image.new('RGB', (200, 200), 'white')
    draw = ImageDraw.Draw(image)
    for x in range(50, 150, 5):
        draw.line((x, 50, x, 150), fill='black', width=2)
    for y in range(50, 150, 5):
        draw.line((50, y, 150, y), fill='blue', width=2)
    local = {'kind': kind, 'box': [300, 300, 700, 700]}
    animated = emoji._animate_local(image, local, 1.5707963267948966)
    assert animated.tobytes() != image.tobytes()
    assert animated.crop((0, 0, 20, 20)).tobytes() == image.crop((0, 0, 20, 20)).tobytes()
    assert emoji._animate_local(image, None, 1).tobytes() == image.tobytes()


def test_v3_theme_phrases_are_all_available_in_emotion_library():
    source = json.loads((emoji.ROOT / 'pet_emoji_captions_v3.json').read_text(encoding='utf-8'))
    assert len(source['themes']) == 14
    assert all(len(theme['captions']) == 24 for theme in source['themes'])
    available = {caption for item in emoji.LIBRARY.values() for caption in item['captions']}
    for theme in source['themes']:
        assert set(theme['captions']) <= available


def test_out_of_sample_but_existing_phrase_is_rejected(monkeypatch):
    from services import miniprogram_pet_image_service as vision
    monkeypatch.setattr(emoji, 'get_qwen_config', lambda _: {'api_key': 'test'})
    def recognize(content, cfg, prompt, **kwargs):
        choices = json.loads(prompt.split('候选库：', 1)[1])
        other = next(x for x in emoji.LIBRARY['开心']['captions'] if x not in choices['开心'])
        return {'items': [{'index': i, 'category': '开心', 'captions': [other]}
                          for i in range(1, 10)]}, 'test'
    monkeypatch.setattr(vision, 'vision_json', recognize)
    with pytest.raises(ValueError):
        emoji._match_sheet(Image.new('RGB', (300, 300), 'white'))


@pytest.mark.parametrize(('caption', 'beats'), [
    ('来啦！', 2), ('这就去办', 4), ('OK！', 1), ('好，来啦', 3),
])
def test_silent_speech_beats_follow_caption(caption, beats):
    envelope = emoji._speech_envelope(caption)
    assert envelope.count(1.0) == beats
    assert envelope[:3] == [0.0, 0.65, 1.0]
    assert envelope[-3:] == [0.0, 0.0, 0.0]


def test_silent_speech_punctuation_pauses_and_empty_caption_falls_back():
    assert len(emoji._speech_envelope('好，来')) == len(emoji._speech_envelope('好来')) + 2
    assert emoji._speech_envelope('！？') == []


def test_speech_mouth_allowed_for_all_emotions_and_fallback_preserved():
    candidate = {'kind': 'mouth', 'box': [200, 200, 400, 400], 'confidence': 'high'}
    assert all(emoji._validate_local(candidate, category) for category in emoji.LIBRARY)
    assert emoji._validate_local({**candidate, 'confidence': 'low'}, '回应') is None
    assert emoji._validate_local({'kind': 'paw', 'box': [200, 200, 400, 400],
                                  'confidence': 'high'}, '回应')['kind'] == 'paw'


def test_gif_generation_passes_text_driven_mouth_envelope(monkeypatch):
    local = {'kind': 'mouth', 'box': [200, 200, 400, 400]}
    monkeypatch.setattr(emoji, '_match_sheet', lambda sheet: [('来啦！', 'zoom', local, '回应')] * 9)
    observed = []
    def frame(tile, caption, motion='none', phase=0, local=None, category=None, mouth_openness=None):
        if local:
            observed.append(mouth_openness)
        level = round((mouth_openness or 0) * 200)
        return Image.new('RGB', (32, 32), (level, 0, 0))
    monkeypatch.setattr(emoji, '_frame', frame)
    source = BytesIO()
    Image.new('RGB', (300, 300), 'white').save(source, 'JPEG')
    items = emoji.make_emoji(source.getvalue())
    envelope = emoji._speech_envelope('来啦！')
    assert len(items) == 9
    assert observed == envelope * 9
    with Image.open(BytesIO(items[0]['gif'])) as gif:
        assert gif.n_frames > 1
