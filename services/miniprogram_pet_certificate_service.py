"""Requirement 72: Pet commemorative certificate generation & storage (neuter certificate).

Renders a high-resolution parchment-style commemorative certificate with Pillow using
the bundled OFL Chinese serif font (`ZCOOLXiaoWei-Regular.ttf`), persists certificate
records & image URLs, and synchronizes `neutered` / `neutered_date` back to
`miniprogram_cat_profile`.
"""
from __future__ import annotations

from datetime import date, datetime, timezone
from io import BytesIO
import json
import logging
import math
import os
from pathlib import Path
import re
import threading
from typing import Any, Callable
import uuid
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
FONT_SERIF_PATH = ROOT / "assets" / "fonts" / "ZCOOLXiaoWei-Regular.ttf"
FONT_FALLBACK_PATH = ROOT / "assets" / "fonts" / "ZCOOLKuaiLe-Regular.ttf"

CERT_TABLE = "miniprogram_pet_certificate"
PROFILE_TABLE = "miniprogram_cat_profile"

CERT_ID_RE = re.compile(r"^[a-f0-9]{32}$")
PET_IMAGE_PATH_RE = re.compile(r"^/api/miniprogram/pet-images/([a-f0-9]{32})$")
MOMENT_IMAGE_PATH_RE = re.compile(r"^/api/miniprogram/moment-images/([a-f0-9]{32})$")

CERTIFICATE_TYPES: dict[str, dict[str, str]] = {
    "neuter": {
        "id": "neuter",
        "name": "绝育证书",
        "eyebrow_left": "宠析",
        "eyebrow_right": "成长纪念",
        "headline": "绝育证书",
        "award_text": "勇敢完成绝育手术，荣获勇气勋章",
        "disclaimer": "仅供纪念，不作为医疗证明",
        "date_label": "绝育日期",
    },
}

_schema_lock = threading.Lock()
_schema_ready = False
logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _connect():
    import pymysql
    from pymysql.cursors import DictCursor
    from app_config import get_mysql_config

    return pymysql.connect(**get_mysql_config(), cursorclass=DictCursor, autocommit=False)


def _clean_text(value: Any, max_length: int) -> str:
    text = str(value if value is not None else "").strip()
    if len(text) > max_length:
        raise ValueError(f"字段长度不能超过 {max_length} 个字符")
    return text


def _clean_user_id(value: Any) -> str:
    uid = str(value if value is not None else "").strip()
    if not uid or len(uid) > 128:
        raise PermissionError("请先登录")
    return uid


def _clean_profile_id(value: Any) -> str:
    pid = str(value if value is not None else "").strip()
    if not CERT_ID_RE.fullmatch(pid):
        raise ValueError("请选择有效的宠物档案（profile_id）")
    return pid


def normalize_certificate_type(value: Any) -> str:
    raw = str(value if value is not None else "neuter").strip().lower()
    if not raw or raw in {"neuter", "neuter_certificate", "绝育证书", "绝育"}:
        return "neuter"
    if raw in CERTIFICATE_TYPES:
        return raw
    raise ValueError("暂不支持该证书类型")


def parse_event_date(value: Any) -> date:
    raw = str(value if value is not None else "").strip()
    if not raw:
        raise ValueError("请选择绝育日期（YYYY-MM-DD）")
    # Also accept "YYYY年M月D日" or "YYYY/MM/DD" for convenience
    normalized = raw.replace("/", "-")
    m = re.fullmatch(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日?", normalized)
    if m:
        normalized = f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    try:
        parsed = datetime.strptime(normalized, "%Y-%m-%d").date()
    except ValueError as exc:
        raise ValueError("绝育日期格式需为 YYYY-MM-DD") from exc
    if parsed.year < 1990 or parsed.year > 2100:
        raise ValueError("绝育日期超出有效范围")
    return parsed


def format_chinese_date(d: date) -> str:
    return f"{d.year} 年 {d.month} 月 {d.day} 日"


def list_certificate_types() -> dict[str, Any]:
    items = [
        {
            "id": meta["id"],
            "name": meta["name"],
            "headline": meta["headline"],
            "award_text": meta["award_text"],
            "disclaimer": meta["disclaimer"],
            "date_label": meta["date_label"],
        }
        for meta in CERTIFICATE_TYPES.values()
    ]
    return {"ok": True, "items": items}


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat(timespec="seconds") if isinstance(value, datetime) else value.isoformat()
    return str(value)


def _format_certificate(row: dict[str, Any]) -> dict[str, Any]:
    ctype = row.get("certificate_type") or "neuter"
    meta = CERTIFICATE_TYPES.get(ctype, CERTIFICATE_TYPES["neuter"])
    event_date_val = row.get("event_date")
    if isinstance(event_date_val, datetime):
        event_date_obj = event_date_val.date()
    elif isinstance(event_date_val, date):
        event_date_obj = event_date_val
    else:
        event_date_obj = parse_event_date(event_date_val)
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "profile_id": row["profile_id"],
        "certificate_type": ctype,
        "certificate_type_name": meta["name"],
        "pet_name": row["pet_name"],
        "pet_avatar_url": row.get("pet_avatar_url") or "",
        "event_date": event_date_obj.isoformat(),
        "event_date_text": format_chinese_date(event_date_obj),
        "neutered_date": event_date_obj.isoformat(),
        "image_url": row["image_url"],
        "award_text": meta["award_text"],
        "disclaimer": meta["disclaimer"],
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def init_pet_certificate_tables(
    *,
    conn_factory: Callable[[], Any] | None = None,
    force: bool = False,
) -> None:
    """Create Requirement 72 certificate table and ensure profile neutered_date column."""
    global _schema_ready
    if _schema_ready and not force and conn_factory is None:
        return
    connect = conn_factory or _connect
    with _schema_lock:
        if _schema_ready and not force and conn_factory is None:
            return
        with connect() as conn:
            with conn.cursor() as cursor:
                cursor.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {CERT_TABLE} (
                        id CHAR(32) NOT NULL,
                        user_id VARCHAR(128) NOT NULL,
                        profile_id CHAR(32) NOT NULL,
                        certificate_type VARCHAR(32) NOT NULL DEFAULT 'neuter',
                        pet_name VARCHAR(64) NOT NULL,
                        pet_avatar_url VARCHAR(1024) NOT NULL DEFAULT '',
                        event_date DATE NOT NULL,
                        image_url VARCHAR(2048) NOT NULL,
                        meta_json TEXT NULL,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        PRIMARY KEY (id),
                        UNIQUE KEY uq_mini_pet_cert_user_pet_type (user_id, profile_id, certificate_type),
                        KEY idx_mini_pet_cert_user (user_id, updated_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
                # Ensure miniprogram_cat_profile has neutered_date column if table exists
                cursor.execute(f"SHOW TABLES LIKE '{PROFILE_TABLE}'")
                if cursor.fetchone():
                    cursor.execute(f"SHOW COLUMNS FROM {PROFILE_TABLE}")
                    cols = {str(r.get("Field") or "") for r in (cursor.fetchall() or [])}
                    if "neutered_date" not in cols:
                        cursor.execute(
                            f"ALTER TABLE {PROFILE_TABLE} ADD COLUMN neutered_date DATE NULL AFTER neutered"
                        )
            conn.commit()
        if conn_factory is None:
            _schema_ready = True


def _load_font(size: int):
    from PIL import ImageFont

    font_path = FONT_SERIF_PATH if FONT_SERIF_PATH.is_file() else FONT_FALLBACK_PATH
    if font_path.is_file():
        return ImageFont.truetype(str(font_path), size)
    return ImageFont.load_default()


def _draw_spaced_centered_text(
    draw,
    cx: float,
    y: float,
    text: str,
    font,
    fill: tuple[int, int, int] | str,
    *,
    letter_spacing: float = 0.0,
    stroke_width: int = 0,
) -> float:
    """Draw centered text with optional letter spacing and return total rendered width."""
    if not text:
        return 0.0
    widths = [draw.textlength(ch, font=font) for ch in text]
    total_w = sum(widths) + max(0, len(text) - 1) * letter_spacing
    x = cx - total_w / 2.0
    for ch, ch_w in zip(text, widths):
        draw.text(
            (x, y),
            ch,
            font=font,
            fill=fill,
            stroke_width=stroke_width,
            stroke_fill=fill if stroke_width else None,
        )
        x += ch_w + letter_spacing
    return total_w


def _draw_decorative_frame(draw, width: int, height: int) -> None:
    """Draw the warm parchment double-line golden frame with recessed square corners."""
    # Outer light cream border margin + warm parchment body
    draw.rectangle([0, 0, width, height], fill=(253, 250, 242))
    # Subtle parchment inner fill
    m_out = 48
    m_in = 72
    notch = 28
    gold_outer = (202, 165, 96)
    gold_inner = (224, 198, 146)
    parchment = (250, 245, 231)

    draw.rectangle([m_out, m_out, width - m_out, height - m_out], fill=parchment)

    # Outer main border (3px at 2x = 6px)
    x0, y0, x1, y1 = m_out, m_out, width - m_out, height - m_out
    draw.rectangle([x0, y0, x1, y1], outline=gold_outer, width=6)

    # Inner hairline border
    ix0, iy0, ix1, iy1 = m_in, m_in, width - m_in, height - m_in
    draw.rectangle([ix0, iy0, ix1, iy1], outline=gold_inner, width=2)

    # Corner square ornaments (matching the classical certificate corner boxes)
    for cx, cy in ((x0, y0), (x1 - notch, y0), (x0, y1 - notch), (x1 - notch, y1 - notch)):
        draw.rectangle([cx, cy, cx + notch, cy + notch], fill=(253, 250, 242), outline=gold_outer, width=5)
        draw.rectangle([cx + 7, cy + 7, cx + notch - 7, cy + notch - 7], outline=gold_inner, width=2)


def _draw_diamond_divider(
    draw,
    center_x: int,
    center_y: int,
    inner_gap: int,
    outer_span: int,
    *,
    with_diamond: bool = True,
) -> None:
    line_color = (218, 191, 138)
    diamond_color = (202, 165, 96)

    # Left line
    draw.line([(center_x - outer_span, center_y), (center_x - inner_gap, center_y)], fill=line_color, width=3)
    # Right line
    draw.line([(center_x + inner_gap, center_y), (center_x + outer_span, center_y)], fill=line_color, width=3)

    if with_diamond:
        d = 12
        for dx in (center_x - inner_gap - 54, center_x + inner_gap + 54):
            draw.polygon(
                [(dx, center_y - d), (dx + d, center_y), (dx, center_y + d), (dx - d, center_y)],
                fill=diamond_color,
            )


def _make_default_pet_avatar(diameter: int):
    """Draw a warm minimal cat-face avatar when the pet profile has no uploaded photo."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (diameter, diameter), (242, 232, 210, 255))
    draw = ImageDraw.Draw(img)
    cx, cy = diameter // 2, diameter // 2
    r = int(diameter * 0.28)
    fur = (212, 179, 128, 255)
    inner_ear = (238, 215, 186, 255)
    dark = (107, 81, 56, 255)

    # Ears
    draw.polygon([(cx - r, cy - int(r * 0.2)), (cx - int(r * 0.85), cy - int(r * 1.18)), (cx - int(r * 0.15), cy - int(r * 0.72))], fill=fur)
    draw.polygon([(cx + r, cy - int(r * 0.2)), (cx + int(r * 0.85), cy - int(r * 1.18)), (cx + int(r * 0.15), cy - int(r * 0.72))], fill=fur)
    draw.polygon([(cx - int(r * 0.78), cy - int(r * 0.35)), (cx - int(r * 0.72), cy - int(r * 0.92)), (cx - int(r * 0.30), cy - int(r * 0.65))], fill=inner_ear)
    draw.polygon([(cx + int(r * 0.78), cy - int(r * 0.35)), (cx + int(r * 0.72), cy - int(r * 0.92)), (cx + int(r * 0.30), cy - int(r * 0.65))], fill=inner_ear)

    # Head
    draw.ellipse([cx - r, cy - int(r * 0.78), cx + r, cy + int(r * 0.95)], fill=fur)
    # Eyes
    er = max(6, int(r * 0.11))
    draw.ellipse([cx - int(r * 0.42) - er, cy - er, cx - int(r * 0.42) + er, cy + er], fill=dark)
    draw.ellipse([cx + int(r * 0.42) - er, cy - er, cx + int(r * 0.42) + er, cy + er], fill=dark)
    # Nose & smile
    nr = max(5, int(r * 0.08))
    draw.polygon([(cx - nr, cy + int(r * 0.15)), (cx + nr, cy + int(r * 0.15)), (cx, cy + int(r * 0.28))], fill=(184, 118, 92, 255))
    draw.arc([cx - int(r * 0.24), cy + int(r * 0.16), cx, cy + int(r * 0.44)], start=0, end=170, fill=dark, width=4)
    draw.arc([cx, cy + int(r * 0.16), cx + int(r * 0.24), cy + int(r * 0.44)], start=10, end=180, fill=dark, width=4)
    return img


def _paste_circular_avatar(canvas, avatar_bytes: bytes | None, center_x: int, center_y: int, diameter: int) -> None:
    from PIL import Image, ImageDraw, ImageOps

    draw = ImageDraw.Draw(canvas)
    # Double golden halo ring
    outer_r = diameter // 2 + 16
    inner_r = diameter // 2 + 6
    draw.ellipse(
        [center_x - outer_r, center_y - outer_r, center_x + outer_r, center_y + outer_r],
        fill=(250, 245, 231),
        outline=(205, 169, 102),
        width=5,
    )
    draw.ellipse(
        [center_x - inner_r, center_y - inner_r, center_x + inner_r, center_y + inner_r],
        fill=(255, 252, 246),
        outline=(232, 211, 168),
        width=3,
    )

    avatar_img = None
    if avatar_bytes:
        try:
            with Image.open(BytesIO(avatar_bytes)) as src:
                normalized = ImageOps.exif_transpose(src).convert("RGBA")
                fitted = ImageOps.fit(normalized, (diameter, diameter), method=Image.Resampling.LANCZOS)
                backdrop = Image.new("RGBA", (diameter, diameter), (244, 236, 218, 255))
                backdrop.alpha_composite(fitted)
                avatar_img = backdrop
        except Exception:
            logger.warning("Failed to decode pet avatar for certificate; using default placeholder")
    if avatar_img is None:
        avatar_img = _make_default_pet_avatar(diameter)

    mask = Image.new("L", (diameter, diameter), 0)
    ImageDraw.Draw(mask).ellipse([0, 0, diameter - 1, diameter - 1], fill=255)
    canvas.paste(avatar_img, (center_x - diameter // 2, center_y - diameter // 2), mask)


def _draw_courage_medal(draw, cx: int, cy: int) -> None:
    """Draw the golden scalloped courage medal with red ribbons and cute paw print."""
    # Red swallowtail ribbons behind the medal
    ribbon_main = (214, 77, 50)
    ribbon_dark = (182, 57, 36)
    left_ribbon = [
        (cx - 56, cy + 32),
        (cx - 10, cy + 44),
        (cx - 32, cy + 168),
        (cx - 58, cy + 142),
        (cx - 84, cy + 164),
    ]
    right_ribbon = [
        (cx + 56, cy + 32),
        (cx + 10, cy + 44),
        (cx + 32, cy + 168),
        (cx + 58, cy + 142),
        (cx + 84, cy + 164),
    ]
    draw.polygon(left_ribbon, fill=ribbon_main, outline=ribbon_dark)
    draw.polygon(right_ribbon, fill=ribbon_main, outline=ribbon_dark)

    # Scalloped golden badge rosette (16 petals)
    rosette_r = 88
    petal_r = 22
    gold_outer = (212, 152, 46)
    gold_mid = (239, 193, 92)
    gold_inner = (252, 232, 169)
    paw_color = (196, 134, 34)

    for i in range(16):
        ang = (2.0 * math.pi * i) / 16.0
        px = cx + math.cos(ang) * (rosette_r - 8)
        py = cy + math.sin(ang) * (rosette_r - 8)
        draw.ellipse([px - petal_r, py - petal_r, px + petal_r, py + petal_r], fill=gold_outer)

    # Concentric golden discs
    draw.ellipse([cx - 80, cy - 80, cx + 80, cy + 80], fill=gold_mid, outline=gold_outer, width=5)
    draw.ellipse([cx - 64, cy - 64, cx + 64, cy + 64], fill=gold_inner, outline=(224, 173, 66), width=4)

    # Paw print emblem inside the medal (main pad + 4 toe beans)
    draw.ellipse([cx - 26, cy - 4, cx + 26, cy + 34], fill=paw_color)
    draw.ellipse([cx - 16, cy - 12, cx + 16, cy + 16], fill=paw_color)
    toes = [
        (cx - 34, cy - 16, 11, 14),
        (cx - 13, cy - 30, 11, 15),
        (cx + 13, cy - 30, 11, 15),
        (cx + 34, cy - 16, 11, 14),
    ]
    for tx, ty, rx, ry in toes:
        draw.ellipse([tx - rx, ty - ry, tx + rx, ty + ry], fill=paw_color)


def render_certificate_png(
    *,
    pet_name: str,
    event_date: date,
    certificate_type: str = "neuter",
    avatar_bytes: bytes | None = None,
) -> bytes:
    """Render a crisp 960x1200 commemorative certificate PNG (2x supersampled)."""
    from PIL import Image, ImageDraw

    ctype = normalize_certificate_type(certificate_type)
    meta = CERTIFICATE_TYPES[ctype]

    # Render at 2x (1920 x 2400) and downsample to 960 x 1200 for crisp anti-aliasing
    W, H = 1920, 2400
    canvas = Image.new("RGBA", (W, H), (253, 250, 242, 255))
    draw = ImageDraw.Draw(canvas)

    _draw_decorative_frame(draw, W, H)

    # 1. Eyebrow: 宠析 • 成长纪念
    eyebrow_font = _load_font(48)
    eyebrow_color = (168, 138, 86)
    left_txt = meta["eyebrow_left"]
    right_txt = meta["eyebrow_right"]
    spacing = 8.0
    lw = sum(draw.textlength(c, font=eyebrow_font) for c in left_txt) + max(0, len(left_txt) - 1) * spacing
    rw = sum(draw.textlength(c, font=eyebrow_font) for c in right_txt) + max(0, len(right_txt) - 1) * spacing
    dot_gap = 46.0
    total_eyebrow = lw + dot_gap + rw
    start_x = (W - total_eyebrow) / 2.0
    eyebrow_y = 210
    cur_x = start_x
    for ch in left_txt:
        draw.text((cur_x, eyebrow_y), ch, font=eyebrow_font, fill=eyebrow_color)
        cur_x += draw.textlength(ch, font=eyebrow_font) + spacing
    dot_cx = start_x + lw + dot_gap / 2.0
    dot_cy = eyebrow_y + 26
    draw.ellipse([dot_cx - 6, dot_cy - 6, dot_cx + 6, dot_cy + 6], fill=eyebrow_color)
    cur_x = start_x + lw + dot_gap
    for ch in right_txt:
        draw.text((cur_x, eyebrow_y), ch, font=eyebrow_font, fill=eyebrow_color)
        cur_x += draw.textlength(ch, font=eyebrow_font) + spacing

    # 2. Main headline: 绝育证书
    headline_font = _load_font(152)
    _draw_spaced_centered_text(
        draw,
        W / 2.0,
        320,
        meta["headline"],
        headline_font,
        (76, 54, 36),
        letter_spacing=18.0,
        stroke_width=2,
    )

    # 3. Circular avatar + flanking diamond dividers
    avatar_cy = 840
    avatar_diam = 520
    _draw_diamond_divider(draw, W // 2, avatar_cy, inner_gap=avatar_diam // 2 + 46, outer_span=660, with_diamond=True)
    _paste_circular_avatar(canvas, avatar_bytes, W // 2, avatar_cy, avatar_diam)

    # 4. Pet name (auto-fit font size for long names)
    display_name = str(pet_name or "").strip() or "毛孩子"
    name_size = 112
    while name_size > 56:
        name_font = _load_font(name_size)
        if draw.textlength(display_name, font=name_font) <= W - 360:
            break
        name_size -= 8
    _draw_spaced_centered_text(
        draw,
        W / 2.0,
        1220,
        display_name,
        name_font,
        (64, 44, 28),
        letter_spacing=6.0 if len(display_name) <= 6 else 2.0,
        stroke_width=2,
    )

    # 5. Date & award copy
    body_font = _load_font(66)
    body_color = (108, 84, 58)
    date_line = f"于 {format_chinese_date(event_date)}"
    _draw_spaced_centered_text(draw, W / 2.0, 1410, date_line, body_font, body_color, letter_spacing=3.0)
    _draw_spaced_centered_text(draw, W / 2.0, 1530, meta["award_text"], body_font, body_color, letter_spacing=3.0)

    # 6. Bottom courage medal + flanking lines
    medal_cy = 1870
    _draw_diamond_divider(draw, W // 2, medal_cy, inner_gap=148, outer_span=520, with_diamond=False)
    _draw_courage_medal(draw, W // 2, medal_cy)

    # Downsample 2x -> 960x1200 RGB PNG
    final_img = canvas.convert("RGB").resize((960, 1200), Image.Resampling.LANCZOS)
    output = BytesIO()
    final_img.save(output, format="PNG", optimize=True)
    return output.getvalue()


def _load_pet_avatar_bytes(user_id: str, profile: dict[str, Any]) -> bytes | None:
    """Resolve raw bytes of the pet's avatar from local storage, OSS signed URL, or HTTPS."""
    avatar_image_id = str(profile.get("avatar_image_id") or "").strip()
    avatar_url = str(profile.get("avatar_url") or "").strip()

    if not avatar_image_id and avatar_url:
        m_pet = PET_IMAGE_PATH_RE.fullmatch(avatar_url)
        if m_pet:
            avatar_image_id = m_pet.group(1)

    if avatar_image_id:
        try:
            from services.miniprogram_pet_image_service import get_pet_image

            info = get_pet_image(avatar_image_id, user_id=user_id)
            if info.get("storage_path"):
                return Path(info["storage_path"]).read_bytes()
            if info.get("redirect_url"):
                import requests

                with requests.get(info["redirect_url"], timeout=(3, 8)) as resp:
                    if resp.ok and len(resp.content) <= 10 * 1024 * 1024:
                        return resp.content
        except Exception:
            logger.warning("Unable to load pet avatar_image_id=%s for certificate", avatar_image_id)

    if avatar_url:
        m_moment = MOMENT_IMAGE_PATH_RE.fullmatch(avatar_url)
        if m_moment:
            try:
                from services.miniprogram_moment_image_service import get_moment_image

                info = get_moment_image(m_moment.group(1))
                if info.get("storage_path"):
                    return Path(info["storage_path"]).read_bytes()
                if info.get("redirect_url"):
                    import requests

                    with requests.get(info["redirect_url"], timeout=(3, 8)) as resp:
                        if resp.ok and len(resp.content) <= 10 * 1024 * 1024:
                            return resp.content
            except Exception:
                logger.warning("Unable to load moment avatar url=%s for certificate", avatar_url)
        elif avatar_url.startswith("https://"):
            parsed = urlparse(avatar_url)
            host = (parsed.hostname or "").lower()
            oss_base = os.getenv("ALIYUN_OSS_PUBLIC_BASE_URL", "").strip()
            oss_host = (urlparse(oss_base).hostname or "").lower() if oss_base else ""
            if host in {"chongxi.cloud", "www.chongxi.cloud", oss_host} or host.endswith(".aliyuncs.com"):
                try:
                    import requests

                    with requests.get(avatar_url, timeout=(3, 8)) as resp:
                        if resp.ok and len(resp.content) <= 10 * 1024 * 1024:
                            return resp.content
                except Exception:
                    logger.warning("Unable to fetch remote avatar url for certificate")
    return None


def _upload_certificate_image(png_bytes: bytes, *, user_id: str, cert_id: str) -> str:
    from werkzeug.datastructures import FileStorage
    from services.miniprogram_moment_image_service import upload_moment_image

    storage = FileStorage(
        stream=BytesIO(png_bytes),
        filename=f"pet-cert-{cert_id}.png",
        content_type="image/png",
    )
    saved = upload_moment_image(storage, user_id=user_id)
    return saved["item"]["url"]


def create_or_update_pet_certificate(
    user_id: str,
    payload: dict[str, Any],
    *,
    conn_factory: Callable[[], Any] | None = None,
    avatar_loader: Callable[[str, dict[str, Any]], bytes | None] | None = None,
    image_uploader: Callable[[bytes, str, str], str] | None = None,
) -> dict[str, Any]:
    """Generate a pet certificate image, store record, and sync pet neuter info."""
    uid = _clean_user_id(user_id)
    if not isinstance(payload, dict):
        raise ValueError("请求体必须为 JSON 对象")

    profile_id = _clean_profile_id(payload.get("profile_id") or payload.get("pet_id"))
    cert_type = normalize_certificate_type(payload.get("certificate_type"))
    event_date = parse_event_date(payload.get("event_date") or payload.get("neutered_date"))
    override_name = _clean_text(payload.get("pet_name") or "", 64)

    init_pet_certificate_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect

    # 1. Verify pet profile ownership and read snapshot
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT * FROM {PROFILE_TABLE} WHERE id=%s AND user_id=%s AND status='active' LIMIT 1",
                (profile_id, uid),
            )
            profile = cursor.fetchone()
    if not profile:
        raise LookupError("宠物档案不存在或不属于当前用户")

    pet_name = override_name or str(profile.get("name") or "").strip()
    if not pet_name:
        raise ValueError("宠物名称不能为空")

    avatar_image_id = str(profile.get("avatar_image_id") or "").strip()
    pet_avatar_url = f"/api/miniprogram/pet-images/{avatar_image_id}" if avatar_image_id else str(profile.get("avatar_url") or "")

    # 2. Load avatar & render high-res certificate PNG
    load_avatar = avatar_loader or _load_pet_avatar_bytes
    avatar_bytes = load_avatar(uid, profile)
    png_bytes = render_certificate_png(
        pet_name=pet_name,
        event_date=event_date,
        certificate_type=cert_type,
        avatar_bytes=avatar_bytes,
    )

    # 3. Upload rendered certificate PNG
    cert_id = uuid.uuid4().hex
    if image_uploader is not None:
        image_url = image_uploader(png_bytes, uid, cert_id)
    else:
        image_url = _upload_certificate_image(png_bytes, user_id=uid, cert_id=cert_id)

    now = _utc_now()
    meta_json = json.dumps(
        {
            "template_version": "neuter-v1",
            "animal_type": profile.get("animal_type") or "cat",
            "breed": profile.get("breed") or "",
        },
        ensure_ascii=False,
    )

    # 4. Upsert certificate record (1 pet x 1 cert type) & sync profile neutered + neutered_date
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                SELECT id FROM {CERT_TABLE}
                WHERE user_id=%s AND profile_id=%s AND certificate_type=%s
                LIMIT 1
                """,
                (uid, profile_id, cert_type),
            )
            existing = cursor.fetchone()
            if existing:
                record_id = existing["id"]
                created = False
                cursor.execute(
                    f"""
                    UPDATE {CERT_TABLE}
                    SET pet_name=%s, pet_avatar_url=%s, event_date=%s,
                        image_url=%s, meta_json=%s, updated_at=%s
                    WHERE id=%s AND user_id=%s
                    """,
                    (pet_name, pet_avatar_url, event_date, image_url, meta_json, now, record_id, uid),
                )
            else:
                record_id = cert_id
                created = True
                cursor.execute(
                    f"""
                    INSERT INTO {CERT_TABLE} (
                        id, user_id, profile_id, certificate_type,
                        pet_name, pet_avatar_url, event_date, image_url,
                        meta_json, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        record_id,
                        uid,
                        profile_id,
                        cert_type,
                        pet_name,
                        pet_avatar_url,
                        event_date,
                        image_url,
                        meta_json,
                        now,
                        now,
                    ),
                )

            if cert_type == "neuter":
                cursor.execute(
                    f"""
                    UPDATE {PROFILE_TABLE}
                    SET neutered=1, neutered_date=%s, updated_at=%s
                    WHERE id=%s AND user_id=%s AND status='active'
                    """,
                    (event_date, now, profile_id, uid),
                )

            cursor.execute(
                f"SELECT * FROM {CERT_TABLE} WHERE id=%s AND user_id=%s LIMIT 1",
                (record_id, uid),
            )
            saved_row = cursor.fetchone()
        conn.commit()

    return {"ok": True, "created": created, "certificate": _format_certificate(saved_row)}


def list_user_pet_certificates(
    user_id: str,
    *,
    profile_id: str | None = None,
    certificate_type: str | None = None,
    limit: int = 50,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    uid = _clean_user_id(user_id)
    limit = max(1, min(100, int(limit)))
    clauses = ["user_id=%s"]
    params: list[Any] = [uid]
    if profile_id:
        clauses.append("profile_id=%s")
        params.append(_clean_profile_id(profile_id))
    if certificate_type:
        clauses.append("certificate_type=%s")
        params.append(normalize_certificate_type(certificate_type))

    init_pet_certificate_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT * FROM {CERT_TABLE} WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT %s",
                (*params, limit),
            )
            rows = list(cursor.fetchall() or [])
    return {"ok": True, "items": [_format_certificate(r) for r in rows]}


def get_user_pet_certificate(
    user_id: str,
    cert_id: str,
    *,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    uid = _clean_user_id(user_id)
    cid = str(cert_id or "").strip()
    if not CERT_ID_RE.fullmatch(cid):
        raise LookupError("证书不存在")
    init_pet_certificate_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT * FROM {CERT_TABLE} WHERE id=%s AND user_id=%s LIMIT 1",
                (cid, uid),
            )
            row = cursor.fetchone()
    if not row:
        raise LookupError("证书不存在")
    return {"ok": True, "certificate": _format_certificate(row)}
