"""Authenticated reference-image generation with durable task status and idempotency."""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid
import warnings
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO

import pymysql
import requests
from PIL import Image, ImageOps, UnidentifiedImageError
from werkzeug.datastructures import FileStorage

from app_config import get_ark_image_config, get_mysql_config
from services.miniprogram_moment_image_service import upload_moment_image
from services.miniprogram_image_prompts import PROMPT_LIMIT, PROMPTS
from services import chengwu_pet_badge as badge
from services import miniprogram_passcode_prompts as passcode_prompts
from services import miniprogram_pet_emoji as pet_emoji

# Prompts are intentionally empty until the corresponding style is supplied.
BADGE_STYLES = {
    'dunhuang-apsaras': {'name': '敦煌飞天', 'prompt': '''以用户上传的宠物照片为唯一主体外貌及体型参考，准确识别并保留宠物的物种、品种特征、毛色分布、花纹、五官比例、耳朵形状、毛发长度、头身比例、胖瘦程度、躯干宽度及四肢粗细等标志性特征，确保主人能够一眼认出自己的毛孩子。

将宠物创作为一位具有拟人化动作的敦煌飞天仙灵。拟人化仅体现在角色身份、服饰、神态及动作上，不改变宠物原有的身体结构和体型特征。

严格遵循原始照片中的宠物身材：圆润的宠物保持圆润，纤瘦的宠物保持纤瘦，短腿宠物保留短腿特征，长毛宠物保留蓬松厚实的毛发轮廓。保持原有头身比例、胸腹宽度、躯干长度与四肢比例，不刻意拉长身体，不缩细腰部，不生成类人胸部、肩膀、手臂或人类身材曲线。

宠物头戴精致的鎏金花冠，搭配莲花宝石、金色流苏、项链及雕花臂钏。身穿根据宠物自身身材定制的敦煌飞天服饰，以石青、石绿、赭石橙、浅金色和象牙白为主，具有精致的金丝刺绣、传统莲花纹样与半透明丝绸质感。服装自然贴合宠物原有身体轮廓，而不是为了适应服装改变宠物体型。

宠物采用自然半直立或轻盈腾空的姿态，一侧前爪轻轻举起，另一侧前爪自然舒展，呈现具有敦煌飞天意境的舞蹈动作。保留真实动物爪子的形态、长度和肉垫特征，不出现人类手掌及手指。通过飘动的披帛、祥云、衣裙与身体动态营造飞天感，而不是通过拉长宠物四肢表现舞姿。

背景为神秘的敦煌石窟，点缀古老矿物色壁画、莲花纹样、祥云与细微金色光尘。采用电影级暖金色逆光、体积光和柔和轮廓光，突出真实细腻的宠物毛发、华丽金饰及通透丝绸。

整体呈现超写实东方奇幻电影摄影风格，神圣、空灵、华丽且富有生命力，同时保留宠物原本的可爱感与真实体态。避免卡通感、塑料感、猫头人身及过度拟人化变形。

采用直径58mm的正圆形徽章素材构图，1:1正方形画布内接正圆。宠物为唯一视觉主体，采用紧凑的居中半身或中近景构图，主体占圆形画面约80%—85%。优先突出宠物面部、胸部毛发及前爪动作，不强制展示完整直立身体。完整保留头部、耳朵和头饰，重要元素距离圆形裁切边缘至少3mm。

圆形内部背景铺满至边缘，不留白边，不添加外圈边框、文字、水印或徽章实体效果。圆形外部为纯白色或透明背景，仅输出可用于实体徽章制作的平面图案。超高清画质，细节清晰。

禁止出现：人类躯干、人类皮肤、人类手指、人类胸部、纤细人形腰部、过长四肢、异常头身比例、额外肢体、宠物体型改变及过度拟人化。'''},
    'lucky-cat': {'name': '招财猫', 'prompt': '''以用户上传的宠物照片为唯一主体外貌参考，准确识别并保留宠物的物种、品种特征、毛色分布、花纹、五官比例、耳朵形状及标志性外貌特征，确保主人能够一眼认出自己的毛孩子。

将宠物创作为一位拟人化的东方招财财神，融合中国传统财神文化、新中式国潮美学、东方符箓艺术与黑金视觉设计。保留真实的宠物头部、毛发、耳朵和爪子，不出现人类面孔及人类手掌。

宠物头戴精致华丽的黑金财神官帽，帽檐点缀红色宝石、金色祥云及传统铜钱纹样。身穿宽大厚实的黑金财神锦袍，搭配朱砂红内衬、鎏金刺绣、祥云纹与如意纹，呈现富贵、威严又可爱的神态。

宠物以拟人化姿态端坐于画面中央，双爪怀抱硕大的金元宝，神态自信从容，略带傲娇与萌趣，仿佛正在向主人赐予财运。

背景采用深邃的纯黑色，叠加大型朱砂红篆刻印章、抽象东方招财符纹、金色铜钱、祥云、毛笔飞白笔触及少量青蓝色装饰线条。周围点缀金元宝、金色光尘与传统吉祥纹样，营造财神降临的仪式感。

画面上方以苍劲有力的金色毛笔书法书写“好运连连”，下方书写“财源广进”，左右辅以少量朱砂印章。确保文字准确清晰，不遮挡宠物面部，不添加其他无意义文字。

整体采用曜石黑、鎏金色、朱砂红三种主色，融合超写实宠物毛发、华丽织物质感、复古烫金印刷及东方符箓平面设计。视觉效果高级、神秘、富贵、喜庆，具有强烈的新中式国潮收藏品气质，避免廉价卡通感和塑料质感。

采用直径58mm的正圆形徽章素材构图，1:1正方形画布内接正圆。宠物为唯一视觉主体，居中半身构图，主体占圆形画面约75%—80%。完整保留宠物头部、耳朵、财神帽及金元宝，重要元素距离圆形裁切边缘至少3mm。

圆形内部图案铺满至边缘，不留白边，不添加外圈边框、实体徽章效果或水印。圆形外部为透明背景，超高清细节，仅输出可用于实体徽章制作的平面图案。'''},
    'pet-attitude': {'name': '毛孩子有脾气', 'prompt': pet_emoji.MARKER + pet_emoji.PROMPT},
    'cat-cultivator': {'name': '喵系修行者', 'prompt': '''以用户上传的猫咪照片为唯一外貌与体型参考，准确保留猫咪的毛色分布、花纹、五官比例、耳朵形状、毛发长度、头身比例和神态特征，确保一眼可认。

将猫咪创作为“山林入定”的东方禅意修行者，拟人化仅体现在动作与气质上，不改变真实猫咪的身体结构，不出现人类身体或手掌。

猫咪闭目静坐于古老树桩上，后腿自然收拢，前爪自然放松，神态平静安宁、一本正经，仿佛正在山林深处冥想、参悟猫生。整体姿态要有“认真修行”的感觉，同时形成与搞笑文案之间的反差萌。

背景为幽深安静的森林，带有青苔、薄雾、虚化树木和柔和金色逆光，空气中有少量金色微尘与落叶。整体为超写实动物摄影风格，深绿色与暖金色调，治愈、自然、空灵、具有东方禅意。

画面下方仅显示这一句搞笑禅意文案：“{caption}”。

文案采用新中式毛笔书法风格或带飞白质感的手写书法风格，颜色为米白色、浅金色或暖米色，可搭配一枚小型朱砂红印章。文字清晰醒目，与山林禅意氛围协调，不遮挡猫咪主体。每张图只能出现一句文案，不添加其他多余文字。

采用58mm正圆形徽章构图，1:1画布，猫咪为唯一主体，居中构图，占圆形画面75%—80%。圆形内铺满，无白边，无水印，圆外透明背景，超高清细节。完整保留猫咪头部、耳朵、前爪和主要打坐姿态，重要元素距离裁切边缘至少3mm。'''},
}
BADGE_STYLES = {key: BADGE_STYLES[key] for key in ('dunhuang-apsaras', 'lucky-cat', 'cat-cultivator', 'pet-attitude')}
_felt_preset = next(item for item in PROMPTS if item['id'] == 'felt')
BADGE_STYLES['felt'] = {'name': _felt_preset['name'], 'prompt': _felt_preset['prompt']}
BADGE_STYLES['pet-new-year'] = {'name': '宠物拜年表情包', 'prompt': pet_emoji.NEW_YEAR_MARKER + pet_emoji.NEW_YEAR_PROMPT}
BADGE_MODEL = 'doubao-seedream-5-5-261028'
CAT_CULTIVATOR_CAPTIONS = (
    '不上班，便成仙', '今日功德：没有发疯', '不争不抢，罐罐除外', '正在渡劫，请勿打扰',
    '心中无事，猫粮满盆', '修的是心，长的是肉', '人间太吵，本喵闭关', '一切随缘，饭点除外',
    '道行不深，饭量不小', '戒骄戒躁，不戒罐罐', '本喵已看淡一切', '别劝，劝就是在修行',
    '烦恼退散，原地躺平', '今天不营业，改天再佛', '先睡一觉，再谈顿悟', '参的是禅，等的是饭',
    '喵生无常，先吃猫条', '心平气和，偶尔炸毛', '功德+1，起床失败', '修仙可以，早起不行',
)

def get_image_config():
    config = get_ark_image_config()
    config['api_key'] = os.getenv('MINIPROGRAM_IMAGE_API_KEY', '').strip() or config['api_key']
    config['model'] = os.getenv('MINIPROGRAM_IMAGE_MODEL', '').strip() or 'doubao-seedream-5-5-261028'
    return config


TABLE = 'miniprogram_image_generation'
MAX_BYTES = 10 * 1024 * 1024

_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix='pet-image')
_slots = threading.BoundedSemaphore(4)
_schema_lock = threading.Lock()
_schema_ready = False
logger = logging.getLogger(__name__)


class BusyError(Exception):
    pass


class ConfigurationError(Exception):
    pass


def _connect():
    return pymysql.connect(**get_mysql_config(), cursorclass=pymysql.cursors.DictCursor)


def init_tables():
    global _schema_ready
    if _schema_ready:
        return
    with _schema_lock:
        if _schema_ready:
            return
        with _connect() as conn:
            with conn.cursor() as cursor:
                cursor.execute(f'''CREATE TABLE IF NOT EXISTS {TABLE} (
                    id CHAR(32) PRIMARY KEY,
                    user_id VARCHAR(128) NOT NULL,
                    request_id VARCHAR(64) NOT NULL,
                    input_hash CHAR(64) NOT NULL,
                    prompt TEXT NOT NULL,
                    model VARCHAR(128) NOT NULL,
                    status VARCHAR(16) NOT NULL,
                    active_user VARCHAR(128) NULL,
                    image_url VARCHAR(2048) NULL,
                    error VARCHAR(300) NULL,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE KEY user_request (user_id, request_id),
                    UNIQUE KEY one_active_task (active_user),
                    KEY user_created (user_id, created_at)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4''')
                cursor.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}_badge (
                    task_id CHAR(32) PRIMARY KEY, receipt VARCHAR(128) NULL, next_check DATETIME NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
                cursor.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}_input (
                    task_id CHAR(32) PRIMARY KEY,
                    content_type VARCHAR(32) NOT NULL,
                    image_data MEDIUMBLOB NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
                cursor.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}_emoji (
                    task_id CHAR(32) PRIMARY KEY, items_json TEXT NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
                cursor.execute(f"""CREATE TABLE IF NOT EXISTS {TABLE}_quota_reset (
                    user_id VARCHAR(128) PRIMARY KEY,
                    reset_at DATETIME NOT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")
            conn.commit()
        _schema_ready = True


def _expire(user_id):
    # A crashed worker cannot leave an account permanently locked.
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"UPDATE {TABLE} SET status='failed',active_user=NULL,error=%s,updated_at=UTC_TIMESTAMP() WHERE user_id=%s AND status IN ('pending','generating') AND model NOT IN (%s,%s) AND created_at < UTC_TIMESTAMP() - INTERVAL 10 MINUTE",
                           ('生成超时，请重新尝试', user_id, badge.MODEL, badge.PASSCODE_MODEL))
            # Closed pages may resume a paid badge during the provider's 24-hour window.
            cursor.execute(f"""UPDATE {TABLE} SET active_user=NULL
                WHERE user_id=%s AND model IN (%s,%s) AND active_user IS NOT NULL
                AND created_at < UTC_TIMESTAMP() - INTERVAL 10 MINUTE""", (user_id, badge.MODEL, badge.PASSCODE_MODEL))
            cursor.execute(f"""UPDATE {TABLE} SET status='failed',active_user=NULL,error='徽章任务已过期'
                WHERE user_id=%s AND model IN (%s,%s) AND status IN ('pending','generating')
                AND created_at < UTC_TIMESTAMP() - INTERVAL 24 HOUR""", (user_id, badge.MODEL, badge.PASSCODE_MODEL))
        conn.commit()


def _find(user_id, *, task_id=None, request_id=None):
    column, value = ('id', task_id) if task_id else ('request_id', request_id)
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f'''SELECT t.*, EXISTS(SELECT 1 FROM {TABLE}_input i WHERE i.task_id=t.id) AS has_input_image,
                (SELECT e.items_json FROM {TABLE}_emoji e WHERE e.task_id=t.id) AS emoji_items_json
                FROM {TABLE} t WHERE t.user_id=%s AND t.{column}=%s LIMIT 1''', (user_id, value))
            return cursor.fetchone()


def _insert(row):
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"INSERT INTO {TABLE} (id,user_id,request_id,input_hash,prompt,model,status,active_user,created_at,updated_at) VALUES (%s,%s,%s,%s,%s,%s,'pending',%s,UTC_TIMESTAMP(),UTC_TIMESTAMP())",
                           (row['id'], row['user_id'], row['request_id'], row['input_hash'], row['prompt'], row['model'], row['user_id']))
            cursor.execute(f'INSERT INTO {TABLE}_input (task_id,content_type,image_data) VALUES (%s,%s,%s)',
                           (row['id'], row['_input_type'], row['_input_content']))
            if row['model'] in (badge.MODEL, badge.PASSCODE_MODEL):
                cursor.execute(f'INSERT INTO {TABLE}_badge (task_id) VALUES (%s)', (row['id'],))
        conn.commit()


def _update(task_id, status, *, image_url=None, error=None, emoji_items=None):
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"UPDATE {TABLE} SET status=%s,image_url=%s,error=%s,active_user=IF(%s IN ('succeeded','failed'),NULL,active_user),updated_at=UTC_TIMESTAMP() WHERE id=%s AND status IN ('pending','generating')",
                           (status, image_url, error, status, task_id))
            if emoji_items is not None and cursor.rowcount:
                cursor.execute(f'INSERT INTO {TABLE}_emoji (task_id,items_json) VALUES (%s,%s)',
                               (task_id, json.dumps(emoji_items, ensure_ascii=False)))
        conn.commit()


def _public(row):
    result = {key: row.get(key) for key in ('id', 'status', 'image_url', 'error')}
    # Emoji sheets are processing intermediates; only individual items are public.
    prompt_text = str(row.get('prompt') or '')
    if prompt_text.startswith((pet_emoji.MARKER, pet_emoji.NEW_YEAR_MARKER)):
        result['image_url'] = None
    if row.get('has_input_image'):
        result['input_image_url'] = f"/api/miniprogram/image-generations/{row['id']}/input-image"
    if row.get('emoji_items_json'):
        result['emoji_items'] = json.loads(row['emoji_items_json'])
    return result


def get_input_image(user_id, task_id):
    if not re.fullmatch(r'[a-f0-9]{32}', task_id or ''):
        raise LookupError('图片不存在')
    init_tables()
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f'''SELECT i.content_type, i.image_data FROM {TABLE}_input i
                JOIN {TABLE} t ON t.id=i.task_id WHERE t.id=%s AND t.user_id=%s LIMIT 1''',
                           (task_id, user_id))
            row = cursor.fetchone()
    if not row:
        raise LookupError('图片不存在')
    return row


def validate_input(image_file, prompt, request_id):
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > PROMPT_LIMIT:
        raise ValueError(f'描述不能为空，且不能超过 {PROMPT_LIMIT} 字')
    if not isinstance(request_id, str) or not re.fullmatch(r'[a-zA-Z0-9_-]{16,64}', request_id):
        raise ValueError('request_id 格式不正确')
    if image_file is None:
        raise ValueError('请上传参考照片')
    image_file.stream.seek(0)
    content = image_file.stream.read(MAX_BYTES + 1)
    image_file.stream.seek(0)
    if not content or len(content) > MAX_BYTES:
        raise ValueError('图片不能为空，且不能超过 10MB')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(BytesIO(content)) as image:
                width, height = image.size
                if image.format not in ('JPEG', 'PNG'):
                    raise ValueError('仅支持 JPG / PNG 图片')
                if min(width, height) <= 14 or width * height > 36000000 or not 1 / 16 <= width / height <= 16:
                    raise ValueError('照片尺寸不支持')
                image.load()
                normalized = ImageOps.exif_transpose(image)
                normalized.thumbnail((2048, 2048))
                background = Image.new('RGB', normalized.size, 'white')
                rgba = normalized.convert('RGBA')
                background.paste(rgba, mask=rgba.getchannel('A'))
                output = BytesIO()
                background.save(output, format='JPEG', quality=94)
                return output.getvalue(), prompt.strip(), request_id
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError('图片无法读取，请重新选择') from exc


def _advance_badge(row, content=None):
    submitted = False
    if row['status'] not in ('pending', 'generating'):
        return _public(row), submitted
    if not badge.api_key():
        raise ConfigurationError('徽章转绘尚未配置')
    task_id = row['id']
    # Serialize calls per task. Persist the receipt and retry clock across restarts.
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"""SELECT receipt, next_check > UTC_TIMESTAMP() AS waiting
                FROM {TABLE}_badge WHERE task_id=%s FOR UPDATE""", (task_id,))
            job = cursor.fetchone()
            cursor.execute(f'SELECT * FROM {TABLE} WHERE id=%s', (task_id,))
            row = cursor.fetchone()
            if row['status'] not in ('pending', 'generating'):
                return _public(row), submitted
            receipt = job['receipt']
            if job['waiting'] or (not receipt and content is None):
                if not receipt and content is not None:
                    raise BusyError('徽章服务暂忙，请稍后重试')
                return _public(row), submitted
            delay = 3
            try:
                if not receipt:
                    receipt, delay = badge.submit(content, row['prompt'], task_id)
                    submitted = True
                    row['status'] = 'generating'
                else:
                    png = badge.poll(receipt)
                    image = FileStorage(stream=png, filename=f'guzi-{task_id}.png', content_type='image/png')
                    saved = upload_moment_image(image, user_id=row['user_id'])
                    row.update(status='succeeded', image_url=saved['item']['url'])
            except badge.BadgeFailed as exc:
                row.update(status='failed', error=str(exc))
            except badge.RetryLater as exc:
                delay = exc.delay
            except (requests.RequestException, ValueError):
                # Reuse the operation ID after an ambiguous submission response.
                delay = 5
            cursor.execute(f"""UPDATE {TABLE}_badge SET receipt=%s,
                next_check=DATE_ADD(UTC_TIMESTAMP(), INTERVAL %s SECOND) WHERE task_id=%s""",
                           (receipt, delay, task_id))
            cursor.execute(f"""UPDATE {TABLE} SET status=%s,image_url=%s,error=%s,
                active_user=IF(%s IN ('succeeded','failed'),NULL,active_user),
                updated_at=UTC_TIMESTAMP() WHERE id=%s""",
                           (row['status'], row.get('image_url'), row.get('error'), row['status'], task_id))
        conn.commit()
    if not receipt and row['status'] != 'failed':
        raise BusyError('徽章服务暂忙，请稍后重试')
    return _public(row), submitted


def _finish_badge(user_id, task_id):
    # Continue collecting the image if the user closes the page. A later GET
    # can resume from the saved receipt if this worker is interrupted.
    try:
        deadline = time.monotonic() + 570
        while time.monotonic() < deadline:
            time.sleep(3)
            row = _find(user_id, task_id=task_id)
            if not row:
                break
            task, _ = _advance_badge(row)
            if task['status'] in ('succeeded', 'failed'):
                break
    except Exception:
        logger.warning('Badge collection interrupted: task=%s', task_id)
    finally:
        _slots.release()


def _count_today_passcode_tasks(user_id):
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""SELECT COUNT(*) AS c FROM {TABLE} WHERE user_id=%s AND prompt LIKE %s
                AND created_at >= UTC_TIMESTAMP() - INTERVAL 24 HOUR AND status <> 'failed'
                AND created_at >= COALESCE((SELECT reset_at FROM {TABLE}_quota_reset WHERE user_id=%s), '1000-01-01')""",
                (user_id, passcode_prompts.PASSCODE_MARKER + '%', user_id),
            )
            return int((cursor.fetchone() or {}).get('c') or 0)


def _advance_passcode_badge(row, content=None, *, chengwu_style=None, chengwu_mode='prompt'):
    submitted = False
    if row['status'] not in ('pending', 'generating'):
        return _public(row), submitted
    if not badge.api_key():
        raise ConfigurationError('徽章口令生图服务尚未配置')
    task_id = row['id']
    with _connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"""SELECT receipt, next_check > UTC_TIMESTAMP() AS waiting
                FROM {TABLE}_badge WHERE task_id=%s FOR UPDATE""", (task_id,))
            job = cursor.fetchone()
            cursor.execute(f'SELECT * FROM {TABLE} WHERE id=%s', (task_id,))
            row = cursor.fetchone()
            if row['status'] not in ('pending', 'generating'):
                return _public(row), submitted
            receipt = job['receipt']
            if job['waiting'] or (not receipt and content is None):
                if not receipt and content is not None:
                    raise BusyError('徽章服务暂忙，请稍后重试')
                return _public(row), submitted
            delay = 3
            try:
                if not receipt:
                    raw_prompt = str(row['prompt'] or '')
                    if raw_prompt.startswith(passcode_prompts.PASSCODE_MARKER):
                        raw_prompt = raw_prompt[len(passcode_prompts.PASSCODE_MARKER):]
                    receipt, delay = badge.submit_prompt(
                        content, raw_prompt, task_id, style=chengwu_style, mode=chengwu_mode
                    )
                    submitted = True
                    row['status'] = 'generating'
                else:
                    png = badge.poll(receipt)
                    image = FileStorage(stream=png, filename=f'guzi-{task_id}.png', content_type='image/png')
                    saved = upload_moment_image(image, user_id=row['user_id'])
                    row.update(status='succeeded', image_url=saved['item']['url'])
            except badge.BadgeFailed as exc:
                row.update(status='failed', error=str(exc))
            except badge.RetryLater as exc:
                delay = exc.delay
            except (requests.RequestException, ValueError):
                delay = 5
            cursor.execute(f"""UPDATE {TABLE}_badge SET receipt=%s,
                next_check=DATE_ADD(UTC_TIMESTAMP(), INTERVAL %s SECOND) WHERE task_id=%s""",
                           (receipt, delay, task_id))
            cursor.execute(f"""UPDATE {TABLE} SET status=%s,image_url=%s,error=%s,
                active_user=IF(%s IN ('succeeded','failed'),NULL,active_user),
                updated_at=UTC_TIMESTAMP() WHERE id=%s""",
                           (row['status'], row.get('image_url'), row.get('error'), row['status'], task_id))
        conn.commit()
    if not receipt and row['status'] != 'failed':
        raise BusyError('徽章服务暂忙，请稍后重试')
    return _public(row), submitted


def _finish_passcode_badge(user_id, task_id):
    try:
        deadline = time.monotonic() + 570
        while time.monotonic() < deadline:
            time.sleep(3)
            row = _find(user_id, task_id=task_id)
            if not row:
                break
            task, _ = _advance_passcode_badge(row)
            if task['status'] in ('succeeded', 'failed'):
                break
    except Exception:
        logger.warning('Passcode badge collection interrupted: task=%s', task_id)
    finally:
        _slots.release()


def create_task(user_id, image_file, prompt, request_id, style=None, play=None, with_caption=None, pair_scene=None, passcode=None):
    if pair_scene is not None and (play not in ('ask', 'reply') or pair_scene not in pet_emoji.CHAT_SCENES):
        raise ValueError('未知双宠接话场景')
    if with_caption is not None:
        if style not in ('pet-attitude', 'pet-new-year') or play is not None:
            raise ValueError('with_caption 仅适用于随机九宫格表情')
        if with_caption not in ('true', 'false'):
            raise ValueError('with_caption 必须为 true 或 false')
    use_caption = with_caption != 'false'
    if play is not None and (style != 'pet-attitude' or play not in pet_emoji.PLAY_SCENES):
        raise ValueError('未知表情玩法')

    passcode_entry = None
    explicit_passcode = passcode is not None and str(passcode).strip() != ''
    if explicit_passcode:
        if style is not None or play is not None:
            raise ValueError('口令生图不能与预设风格或表情玩法同时使用')
        passcode_entry = passcode_prompts.resolve_passcode(passcode)
        if passcode_entry is None:
            raise ValueError('口令无效或活动已结束')
        prompt = passcode_entry['passcode']
    elif style is None and play is None and prompt and str(prompt).strip():
        # Seamless compatibility: if frontend passes a passcode in `prompt`, expand it automatically.
        matched = passcode_prompts.resolve_passcode(prompt)
        if matched is not None:
            passcode_entry = matched

    if style is not None:
        if style not in BADGE_STYLES or prompt:
            raise ValueError('徽章转绘请选择一种预设风格')
        prompt = pet_emoji.play_prompt(pet_emoji.PLAY_SCENES[play]) if play else BADGE_STYLES[style]['prompt']
        if not prompt.strip():
            raise ConfigurationError('该徽章风格正在配置中，请稍后再试')
    content, prompt, request_id = validate_input(image_file, prompt, request_id)
    config = get_image_config()
    passcode_provider = passcode_prompts.effective_provider(passcode_entry) if passcode_entry else None
    if passcode_entry and passcode_provider == 'chengwu':
        if not badge.api_key():
            raise ConfigurationError('徽章口令生图服务尚未配置')
        config = {**config, 'model': badge.PASSCODE_MODEL}
    elif passcode_entry and passcode_provider == 'aladdin':
        config = {'api_key': os.getenv('ALADDIN_API_KEY', '').strip(),
                  'base_url': os.getenv('ALADDIN_BASE_URL', 'https://aladdinapi.top/v1').strip(),
                  'model': os.getenv('ALADDIN_IMAGE_MODEL', 'gpt-image-2.6-sunburst').strip(),
                  'provider': 'aladdin'}
        if not config['api_key'] or not config['model'] or not config['base_url']:
            raise ConfigurationError('阿拉丁口令生图服务尚未配置')
    else:
        if style or passcode_entry:
            config = {**config, 'model': BADGE_MODEL}
        if not config['api_key']:
            raise ConfigurationError('生图服务尚未配置')
    init_tables()
    _expire(user_id)
    digest = hashlib.sha256(content + b'\0' + prompt.encode('utf-8')).hexdigest()
    if style:
        digest = hashlib.sha256(('badge:' + style + ':' + digest).encode()).hexdigest()
    if passcode_entry:
        digest = hashlib.sha256(('passcode:' + passcode_entry['id'] + ':' + digest).encode()).hexdigest()
    if pair_scene and pair_scene != 'door':
        digest = hashlib.sha256(('pair-scene:' + pair_scene + ':' + digest).encode()).hexdigest()
    if not use_caption:
        digest = hashlib.sha256(('without-caption:' + digest).encode()).hexdigest()
    row = _find(user_id, request_id=request_id)
    if row:
        if row['input_hash'] != digest:
            raise ValueError('同一 request_id 不能用于不同照片、风格或描述')
        return _public(row)
    if passcode_entry:
        daily_limit = passcode_prompts.effective_daily_limit(passcode_entry)
        if daily_limit > 0 and _count_today_passcode_tasks(user_id) >= daily_limit:
            raise BusyError(f'今日口令生图已达上限（{daily_limit}次），请明天再试')
    if not _slots.acquire(blocking=False):
        raise BusyError('生成任务较多，请稍后再试')
    try:
        if row is None:
            if passcode_entry:
                prompt, _ = passcode_prompts.build_passcode_prompt(passcode_entry)
            elif style == 'cat-cultivator':
                prompt = prompt.replace('{caption}', secrets.choice(CAT_CULTIVATOR_CAPTIONS))
            elif style == 'pet-attitude' and play:
                scenes = pet_emoji.choose_play_scenes(play, pair_scene) if pair_scene else pet_emoji.choose_play_scenes(play)
                prompt = pet_emoji.play_prompt(scenes)
                play_captions = pet_emoji.play_caption_suggestions(play, scenes)
            elif style == 'pet-attitude':
                prompt = pet_emoji.build_prompt()
            elif style == 'pet-new-year':
                prompt = pet_emoji.build_prompt(theme='new-year')
            row = dict(id=uuid.uuid4().hex, user_id=user_id, request_id=request_id,
                       input_hash=digest, prompt=prompt, model=config['model'], status='pending')
            original = image_file.stream.read(MAX_BYTES + 1)
            image_file.stream.seek(0)
            with Image.open(BytesIO(original)) as source:
                content_type = 'image/png' if source.format == 'PNG' else 'image/jpeg'
            row.update(_input_content=original, _input_type=content_type, has_input_image=True)
            if play:
                row['_play_captions'] = play_captions
            try:
                _insert(row)
            except pymysql.IntegrityError:
                row = _find(user_id, request_id=request_id)
                if row is None:
                    raise BusyError('已有头像正在生成，请稍后重试')
                if row['input_hash'] != digest:
                    raise ValueError('同一 request_id 不能用于不同照片、风格或描述')
                _slots.release()
                return _public(row)
            row.pop('_input_content', None)
            row.pop('_input_type', None)
        if passcode_entry and passcode_provider == 'chengwu':
            task, submitted = _advance_passcode_badge(
                row,
                content,
                chengwu_style=passcode_entry.get('chengwu_style'),
                chengwu_mode=passcode_entry.get('chengwu_mode') or 'prompt',
            )
            if submitted and task['status'] in ('pending', 'generating'):
                try:
                    _executor.submit(_finish_passcode_badge, user_id, row['id'])
                except Exception:
                    _slots.release()
            else:
                _slots.release()
            return task
        try:
            _executor.submit(_run, row, content, config, play, use_caption)
        except Exception:
            _update(row['id'], 'failed', error='任务启动失败，请重试')
            raise
    except Exception:
        _slots.release()
        raise
    return _public(row)


def get_task(user_id, task_id):
    if not re.fullmatch(r'[a-f0-9]{32}', task_id or ''):
        raise LookupError('任务不存在')
    init_tables()
    _expire(user_id)
    row = _find(user_id, task_id=task_id)
    if not row:
        raise LookupError('任务不存在')
    if row['model'] == badge.PASSCODE_MODEL:
        task, _ = _advance_passcode_badge(row)
        return task
    if row['model'] == badge.MODEL:
        # The former Chengwu interface is disabled, including polling of old jobs.
        # task, _ = _advance_badge(row)
        # return task
        return _public(row)
    return _public(row)


def generate_reference_image(content, prompt, config):
    # Base64 input avoids public reference URLs; base64 output avoids expiring vendor URLs.
    payload = {
        'model': config['model'], 'prompt': prompt,
        'image': 'data:image/jpeg;base64,' + base64.b64encode(content).decode('ascii'),
        'size': '2048x2048', 'response_format': 'b64_json', 'watermark': False,
    }
    if config['model'].startswith(('doubao-seedream-5-5', 'doubao-seedream-5-0-pro', 'doubao-seedream-5-0-flash')):
        payload['output_format'] = 'jpeg'
    else:
        payload.update(sequential_image_generation='disabled', stream=False)
    with requests.post(f"{config['base_url']}/images/generations", headers={
        'Authorization': f"Bearer {config['api_key']}", 'Content-Type': 'application/json',
    }, json=payload, timeout=(10, 180)) as response:
        response.raise_for_status()
        payload = response.json()
    items = payload.get('data') or []
    encoded = items[0].get('b64_json') if items and isinstance(items[0], dict) else None
    if not isinstance(encoded, str) or len(encoded) > 40 * 1024 * 1024:
        raise RuntimeError('生图结果为空或格式异常')
    binary = base64.b64decode(encoded, validate=True)
    with Image.open(BytesIO(binary)) as image:
        if image.width * image.height > 16777216:
            raise RuntimeError('生成图片尺寸异常')
        output = BytesIO()
        image.convert('RGB').save(output, 'JPEG', quality=94)
    if output.tell() > MAX_BYTES:
        raise RuntimeError('生成图片过大')
    return output.getvalue()


def _run(row, content, config, play=None, with_caption=True):
    try:
        _update(row['id'], 'generating')
        effective_prompt = str(row['prompt'] or '')
        if effective_prompt.startswith(passcode_prompts.PASSCODE_MARKER):
            effective_prompt = effective_prompt[len(passcode_prompts.PASSCODE_MARKER):]
        if config.get('provider') == 'aladdin':
            from services.aladdin_image_generation import generate
            generated = generate(content, effective_prompt, base_url=config['base_url'],
                                 api_key=config['api_key'], model=config['model'])
        else:
            generated = generate_reference_image(content, effective_prompt, config)
        if play:
            count = len(pet_emoji.PLAY_SCENES[play])
            items = []
            for index, png in enumerate(pet_emoji.play_cutouts(generated, count)):
                image = FileStorage(stream=BytesIO(png), filename=f'play-{row["id"]}-{index}.png',
                                    content_type='image/png')
                url = upload_moment_image(image, user_id=row['user_id'])['item']['url']
                suggestions = row.get('_play_captions', [])
                captions = suggestions[index] if index < len(suggestions) else []
                items.append({'png_url': url, 'caption': captions[0] if captions else '',
                              'caption_suggestions': captions})
            _update(row['id'], 'succeeded', image_url=items[0]['png_url'], emoji_items=items)
            return
        emoji_items = None
        items = None
        is_new_year_emoji = row['prompt'].startswith(pet_emoji.NEW_YEAR_MARKER)
        if row['prompt'].startswith(pet_emoji.MARKER) or is_new_year_emoji:
            emoji_theme = 'new-year' if is_new_year_emoji else None
            for attempt in range(2):
                try:
                    items = (pet_emoji.make_emoji(generated, with_caption=with_caption, reference_bytes=content)
                             if emoji_theme is None
                             else pet_emoji.make_emoji(generated, with_caption=with_caption, reference_bytes=content, theme=emoji_theme))
                    break
                except (pet_emoji.GeneratedTextError, pet_emoji.GeneratedIdentityError):
                    if attempt == 1:
                        raise
                    logger.info('Retrying emoji sheet after quality check: task=%s', row['id'])
                    generated = generate_reference_image(content, row['prompt'], config)
        if items is not None:
            emoji_items = []
            for index, item in enumerate(items, 1):
                image = FileStorage(stream=BytesIO(item['png']),
                                    filename=f'emoji-{row["id"]}-{index}.png', content_type='image/png')
                url = upload_moment_image(image, user_id=row['user_id'])['item']['url']
                # Existing clients can still read gif_url; the asset is static PNG.
                emoji_items.append({'caption': item['caption'], 'png_url': url, 'gif_url': url})
            _update(row['id'], 'succeeded', image_url=None, emoji_items=emoji_items)
        else:
            saved = upload_moment_image(FileStorage(stream=BytesIO(generated), filename=f"guzi-{row['id']}.jpg", content_type='image/jpeg'), user_id=row['user_id'])
            _update(row['id'], 'succeeded', image_url=saved['item']['url'])
    except Exception:
        # Do not expose vendor response bodies, API keys or base64 photos to the client/logs.
        logger.warning('Reference image generation failed: task=%s', row['id'])
        try:
            _update(row['id'], 'failed', error='暂时无法生成，请稍后重试')
        except Exception:
            logger.warning('Unable to persist generation failure: task=%s', row['id'])
    finally:
        _slots.release()
