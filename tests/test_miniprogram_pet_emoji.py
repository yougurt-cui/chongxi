from io import BytesIO
import json
import numpy as np
from PIL import Image, ImageDraw
import pytest
from services import miniprogram_pet_emoji as emoji


def test_prompt_contains_nine_different_creative_actions():
    prompt = emoji.build_prompt()
    assert prompt.startswith(emoji.MARKER)
    assert '{{creative_items}}' not in prompt
    assert all(f'{number}.' in prompt for number in range(1, 10))
    assert '绝对不要出现文字' in prompt
    assert '身份一致性优先' in prompt
    assert '不要改变头身比例' in prompt
    assert prompt.count('表情和构图：') == 9
    assert all(item.get('visual_direction') for item in emoji.LIBRARY.values())


def test_nine_emoji_outputs_are_transparent_static_pngs(monkeypatch):
    monkeypatch.setattr(emoji, '_match_sheet', lambda sheet: [('好耶', '开心')] * 9)
    def cutout(image):
        image = image.convert('RGBA')
        alpha = Image.new('L', image.size, 0)
        ImageDraw.Draw(alpha).rectangle((20, 20, image.width - 20, image.height - 20), fill=255)
        image.putalpha(alpha)
        return image
    monkeypatch.setattr(emoji, '_remove_background', cutout)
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
            assert png.mode == 'RGBA' and png.getpixel((0, 0))[3] == 0
        assert 'gif' not in item
    with Image.open(BytesIO(emoji.make_grid(results))) as grid:
        assert grid.size == (960, 960) and grid.mode == 'RGBA'
        assert grid.getpixel((0, 0))[3] == 0


def test_single_vision_call_matches_each_panel(monkeypatch):
    from services import miniprogram_pet_image_service as vision
    calls = []
    monkeypatch.setattr(emoji, 'get_qwen_config', lambda _: {'api_key': 'test'})
    def recognize(content, cfg, prompt, **kwargs):
        calls.append(content)
        choices = json.loads(prompt.split('候选库：', 1)[1])
        assert all(len(options) <= 12 for options in choices.values())
        chosen = choices['开心'][0]
        return {'items': [{'index': i, 'category': '开心', 'captions': [chosen], 'text_present': False}
                          for i in range(9, 0, -1)]}, 'test'
    monkeypatch.setattr(vision, 'vision_json', recognize)
    matches = emoji._match_sheet(Image.new('RGB', (300, 300), 'white'))
    assert len(calls) == 1
    assert len(matches) == 9
    assert all(caption in emoji.LIBRARY['开心']['captions'] and category == '开心'
               for caption, category in matches)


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


def test_emotion_library_has_caption_candidates():
    for item in emoji.LIBRARY.values():
        assert item['captions']
        assert all(isinstance(caption, str) and caption.strip() for caption in item['captions'])


def test_out_of_sample_but_existing_phrase_is_rejected(monkeypatch):
    from services import miniprogram_pet_image_service as vision
    monkeypatch.setattr(emoji, 'get_qwen_config', lambda _: {'api_key': 'test'})
    def recognize(content, cfg, prompt, **kwargs):
        choices = json.loads(prompt.split('候选库：', 1)[1])
        other = next(x for x in emoji.LIBRARY['开心']['captions'] if x not in choices['开心'])
        return {'items': [{'index': i, 'category': '开心', 'captions': [other], 'text_present': False}
                          for i in range(1, 10)]}, 'test'
    monkeypatch.setattr(vision, 'vision_json', recognize)
    with pytest.raises(ValueError):
        emoji._match_sheet(Image.new('RGB', (300, 300), 'white'))



def test_real_segmentation_preserves_subject_and_transparent_background():
    image = Image.new('RGB', (320, 320), 'white')
    draw = ImageDraw.Draw(image)
    draw.ellipse((70, 35, 250, 300), fill='#613624')
    draw.ellipse((100, 105, 130, 135), fill='white')
    draw.ellipse((190, 105, 220, 135), fill='white')
    result = emoji._remove_background(image)
    assert result.mode == 'RGBA'
    assert result.getpixel((0, 0))[3] == 0
    assert result.getpixel((160, 160))[3] > 200


@pytest.mark.parametrize('caption', ['来啦！', '我看不懂但大受震撼'])
def test_bold_caption_fits_without_covering_subject(monkeypatch, caption):
    subject = Image.new('RGBA', (300, 300), (255, 0, 0, 255))
    monkeypatch.setattr(emoji, '_remove_background', lambda tile: subject)
    text = emoji._caption_image(caption)
    assert text.width <= 288 and text.height <= 86
    pixels = np.asarray(text).reshape(-1, 4)
    assert np.any(np.all(pixels == [0, 0, 0, 255], axis=1))
    assert np.any(np.all(pixels == [255, 255, 255, 255], axis=1))
    result = emoji._frame(Image.new('RGB', (300, 300)), caption)
    text_top = 310 - text.height
    lower_pixels = np.asarray(result.crop((0, text_top, 320, 320))).reshape(-1, 4)
    assert not np.any(np.all(lower_pixels == [255, 0, 0, 255], axis=1))


def test_play_cutout_keeps_props_bright_interiors_and_isolated_green_eye():
    tile = Image.new('RGB', (100, 100), '#00ff00')
    draw = ImageDraw.Draw(tile)
    draw.rectangle((8, 15, 24, 94), outline='#b69671', width=3)  # Door jamb, separate from the pet.
    draw.ellipse((33, 18, 76, 75), fill='#513e35')
    draw.ellipse((44, 35, 48, 39), fill='#00ff00')
    draw.rectangle((24, 72, 85, 97), fill='white')  # Blanket.
    cutout = emoji._remove_play_backdrop(tile)
    for point in [(9, 65), (46, 37), (67, 89)]:
        assert cutout.getpixel(point)[3] == 255
    assert cutout.getpixel((16, 45))[3] == 0  # Screen inside the frame.
    assert cutout.getpixel((28, 40))[3] == 0
    assert cutout.getpixel((0, 0))[3] == 0


def test_play_with_unreliable_backdrop_preserves_original_scene():
    tile = Image.new('RGB', (80, 80), 'white')
    ImageDraw.Draw(tile).ellipse((28, 35, 50, 58), fill='#00ff00')
    assert emoji._remove_play_backdrop(tile).tobytes() == tile.convert('RGBA').tobytes()


def test_green_screen_shadow_next_to_cushion_is_transparent():
    tile = Image.new('RGB', (120, 90), '#00ed00')
    draw = ImageDraw.Draw(tile)
    draw.ellipse((4, 47, 88, 78), fill=(8, 48, 4))
    draw.ellipse((10, 25, 83, 66), fill=(141, 105, 183))
    result = emoji._remove_play_backdrop(tile)
    assert result.getpixel((44, 73))[3] == 0
    assert result.getpixel((44, 43))[3] == 255


def test_without_captions_skips_vision_and_returns_transparent_images(monkeypatch):
    monkeypatch.setattr(emoji, '_match_sheet', lambda _: pytest.fail('caption recognition must be skipped'))
    monkeypatch.setattr(emoji, '_caption_image', lambda _: pytest.fail('text must not be rendered'))
    subject = Image.new('RGBA', (100, 80), (200, 30, 10, 255))
    monkeypatch.setattr(emoji, '_remove_background', lambda _: subject.copy())
    source = BytesIO()
    Image.new('RGB', (300, 300), 'white').save(source, 'JPEG')
    items = emoji.make_emoji(source.getvalue(), with_caption=False)
    assert len(items) == 9
    for item in items:
        assert item['caption'] == ''
        with Image.open(BytesIO(item['png'])) as image:
            assert image.size == (320, 320) and image.getpixel((0, 0))[3] == 0
            assert image.getpixel((160, 160)) == (200, 30, 10, 255)
    with Image.open(BytesIO(emoji.make_grid(items))) as grid:
        assert grid.size == (960, 960) and grid.getpixel((0, 0))[3] == 0


def test_paired_scenes_have_shared_props_and_valid_actions(monkeypatch):
    for play, configurations in emoji.PAIRED_SCENES.items():
        assert len(configurations) >= 8
        for prop, entries in configurations.values():
            monkeypatch.setattr(emoji.secrets, 'choice', lambda _, pair=(prop, entries): pair)
            scenes = emoji.choose_play_scenes(play)
            assert len(scenes) == 2
            assert all(prop in scene for scene in scenes)
            for emotion, action, _ in entries:
                assert action in emoji.LIBRARY[emotion]['actions']


def test_chat_scenes_share_props_across_tasks():
    for key, (prop, _, _) in emoji.CHAT_SCENES.items():
        assert prop in emoji.choose_play_scenes('ask', key)[0]
        assert prop in emoji.choose_play_scenes('reply', key)[0]
    assert emoji.choose_play_scenes('ask') == emoji.choose_play_scenes('ask', 'door')


def test_play_action_mismatch_is_rejected(monkeypatch):
    monkeypatch.setitem(emoji.PAIRED_SCENES, 'voice', {'bad': ('道具', [('不存在', '动作', '场景')])})
    with pytest.raises(ValueError, match='不匹配'):
        emoji.choose_play_scenes('voice')


def test_scene_caption_suggestions_follow_selected_pair(monkeypatch):
    for play, configurations in emoji.PAIRED_SCENES.items():
        for prop, entries in configurations.values():
            monkeypatch.setattr(emoji.secrets, 'choice', lambda _, pair=(prop, entries): pair)
            captions = emoji.play_caption_suggestions(play, emoji.choose_play_scenes(play))
            assert len(captions) == 2
            assert all(len(options) >= 12 for options in captions)
            groups = emoji.DECLINE_BOX_CAPTIONS if play == 'decline' and prop == '棕色纸箱' else emoji.SCENE_CAPTIONS[prop]
            assert all(options[:6] == groups[i] for i, options in enumerate(captions))
            assert all(len(text) <= 16 for options in captions for text in options)
    assert len(emoji.play_caption_suggestions('ask', emoji.choose_play_scenes('ask'))[0]) >= 12
    assert len(emoji.play_caption_suggestions('reply', emoji.choose_play_scenes('reply'))[0]) >= 12


def test_five_new_scenes_exist_and_match_intended_plays():
    assert {'aloof', 'foodie', 'comfort', 'snore'} <= set(emoji.PAIRED_SCENES['voice'])
    assert 'playful_mess' in emoji.PAIRED_SCENES['mischief']


def test_each_panel_has_one_key_action_and_flexible_expression(monkeypatch):
    for play, configurations in emoji.PAIRED_SCENES.items():
        for prop, entries in configurations.values():
            monkeypatch.setattr(emoji.secrets, 'choice', lambda _, pair=(prop, entries): pair)
            scenes = emoji.choose_play_scenes(play)
            for scene, (_, action, _) in zip(scenes, entries):
                assert scene.count('关键动作：') == 1
                assert f'关键动作：{action}' in scene
            prompt = emoji.play_prompt(scenes)
            assert '眼神、耳朵、嘴部和其他肢体可自由变化' in prompt


def test_curated_scenes_are_paired_and_reference_matching_caption_sets():
    additions = emoji.CURATED_SCENE_LIBRARY['scenes']
    assert sum(len(scenes) for scenes in additions.values()) == 15
    for play, scenes in additions.items():
        for key, (prop, entries) in scenes.items():
            assert emoji.PAIRED_SCENES[play][key] == [prop, entries]
            assert len(entries) == 2 and len(emoji.SCENE_CAPTIONS[prop]) == 2
            for emotion, action, context in entries:
                assert action in emoji.LIBRARY[emotion]['actions']
                assert prop in context
            assert all(len(lines) == 6 and all(len(line) <= 16 for line in lines)
                       for lines in emoji.SCENE_CAPTIONS[prop])


def test_play_prompt_preserves_natural_connections_and_allows_occlusion():
    prompt = emoji.play_prompt(('从门框后探头', '在门框后侧看'))
    assert '可见部分连续连接' in prompt
    assert '允许道具遮挡身体' in prompt
    assert '不能将身体误画成背景或透明缺口' in prompt


def test_generated_text_or_missing_check_is_rejected(monkeypatch):
    from services import miniprogram_pet_image_service as vision
    monkeypatch.setattr(emoji, 'get_qwen_config', lambda _: {'api_key': 'test'})
    def recognize(content, cfg, prompt, **kwargs):
        options = json.loads(prompt.split('候选库：', 1)[1])['开心']
        items = [{'index': i, 'category': '开心', 'captions': [options[0]], 'text_present': i == 9}
                 for i in range(1, 10)]
        return {'items': items}, 'test'
    monkeypatch.setattr(vision, 'vision_json', recognize)
    with pytest.raises(emoji.GeneratedTextError):
        emoji._match_sheet(Image.new('RGB', (300, 300), 'white'))


def test_visual_directions_do_not_contain_quoted_dialogue():
    assert all('‘' not in item['visual_direction'] and '’' not in item['visual_direction']
               for item in emoji.LIBRARY.values())


@pytest.mark.parametrize(('failure', 'exception'), [
    ('text_present', emoji.GeneratedTextError),
    ('identity_mismatch', emoji.GeneratedIdentityError),
    ('missing', ValueError),
])
def test_reference_and_text_check_rejects_invalid_sheet(monkeypatch, failure, exception):
    from services import miniprogram_pet_image_service as vision
    monkeypatch.setattr(emoji, 'get_qwen_config', lambda _: {'api_key': 'test'})
    def inspect(content, cfg, prompt, **kwargs):
        items = [{'index': i, 'text_present': False, 'identity_mismatch': False} for i in range(1, 4)]
        if failure == 'missing':
            del items[0]['identity_mismatch']
        else:
            items[0][failure] = True
        return {'items': items}, 'test'
    monkeypatch.setattr(vision, 'vision_json', inspect)
    original = BytesIO()
    Image.new('RGB', (120, 120), 'orange').save(original, 'JPEG')
    with pytest.raises(exception):
        emoji._check_reference_and_text(Image.new('RGB', (300, 300), 'white'), original.getvalue())


def test_reference_and_text_check_inspects_three_rows(monkeypatch):
    from services import miniprogram_pet_image_service as vision
    monkeypatch.setattr(emoji, 'get_qwen_config', lambda _: {'api_key': 'test'})
    calls = []
    def inspect(content, cfg, prompt, **kwargs):
        calls.append(content)
        return {'items': [{'index': i, 'text_present': False, 'identity_mismatch': False}
                          for i in range(1, 4)]}, 'test'
    monkeypatch.setattr(vision, 'vision_json', inspect)
    original = BytesIO()
    Image.new('RGB', (120, 120), 'orange').save(original, 'JPEG')
    emoji._check_reference_and_text(Image.new('RGB', (300, 300), 'white'), original.getvalue())
    assert len(calls) == 3


def test_new_year_accessories_preserve_existing_sheet_constraints():
    prompt = emoji.build_prompt(theme='new-year')
    assert prompt.startswith(emoji.NEW_YEAR_MARKER)
    assert all(f'{number}.' in prompt for number in range(1, 10))
    assert all(item in prompt for item in ('小帽', '耳机', '眼镜', '透明镜片'))
    assert '部分格子' in prompt and '保留几格无道具' in prompt
    assert '完全一致的纯白背景' in prompt
    assert '绝对不要出现文字' in prompt
    assert '不能遮挡面部' in prompt
