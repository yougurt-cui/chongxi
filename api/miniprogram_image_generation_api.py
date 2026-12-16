"""Reference-photo image generation routes for authenticated mini-program users."""
import logging

from flask import Blueprint, Response, jsonify, request
from services.miniprogram_auth_service import require_user_by_token
from services import miniprogram_image_generation_service as service
from services import miniprogram_passcode_prompts as passcode_prompts
from services.miniprogram_image_prompts import PROMPTS, PROMPT_LIMIT

image_generation_api = Blueprint('image_generation_api', __name__, url_prefix='/api/miniprogram/image-generations')
logger = logging.getLogger(__name__)


def _user_id():
    scheme, _, token = request.headers.get('Authorization', '').partition(' ')
    if scheme.lower() != 'bearer' or not token.strip():
        raise PermissionError('请先登录')
    return require_user_by_token(token.strip())['id']


def _respond(work, status=200):
    try:
        user_id = _user_id()
        return jsonify(ok=True, item=work(user_id)), status
    except PermissionError:
        return jsonify(ok=False, error='请先登录'), 401
    except LookupError:
        return jsonify(ok=False, error='任务不存在'), 404
    except ValueError as error:
        return jsonify(ok=False, error=str(error)), 400
    except service.BusyError as error:
        return jsonify(ok=False, error=str(error)), 429
    except service.ConfigurationError as error:
        return jsonify(ok=False, error=str(error)), 503
    except Exception:
        logger.warning('Image generation API failed')
        return jsonify(ok=False, error='生图服务暂时不可用，请稍后重试'), 503


@image_generation_api.post('')
def create_image_generation():
    def create(user_id):
        if request.content_length and request.content_length > service.MAX_BYTES + 64 * 1024:
            raise ValueError('图片不能超过 10MB')
        return service.create_task(user_id, request.files.get('image'), request.form.get('prompt'), request.form.get('request_id'), request.form.get('style'), request.form.get('play'), request.form.get('with_caption'), request.form.get('pair_scene'), request.form.get('passcode'))
    return _respond(create, 202)


@image_generation_api.get('/<task_id>')
def get_image_generation(task_id):
    return _respond(lambda user_id: service.get_task(user_id, task_id))


@image_generation_api.get('/<task_id>/input-image')
def get_input_image(task_id):
    try:
        image = service.get_input_image(_user_id(), task_id)
        return Response(image['image_data'], mimetype=image['content_type'],
                        headers={'Cache-Control': 'private, no-store', 'X-Content-Type-Options': 'nosniff'})
    except PermissionError:
        return jsonify(ok=False, error='请先登录'), 401
    except LookupError:
        return jsonify(ok=False, error='图片不存在'), 404
    except Exception:
        logger.warning('Input image retrieval failed')
        return jsonify(ok=False, error='图片暂时不可用'), 503


@image_generation_api.post('/passcodes/validate')
def validate_image_passcode():
    """Validate whether a user-entered passcode is active without exposing prompt text."""
    payload = request.get_json(silent=True) or {}
    raw = payload.get('passcode') if isinstance(payload, dict) else ''
    return jsonify(passcode_prompts.validate_passcode_public(raw)), 200


@image_generation_api.get('/prompts')
def list_image_prompts():
    # Public metadata, available before sign-in; generation still requires auth.
    styles = service.BADGE_STYLES
    return jsonify(ok=True, items=list(PROMPTS), prompt_limit=PROMPT_LIMIT,
                   passcode_mode_enabled=True,
                   emoji_plays=list(service.pet_emoji.PLAY_SCENES),
                   emoji_chat_scenes=list(service.pet_emoji.CHAT_SCENES),
                   badge_styles=[dict(id=k, name=v['name'], available=bool(v['prompt'].strip())) for k, v in styles.items()])
