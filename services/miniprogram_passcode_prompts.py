"""Requirement 71: Passcode-triggered prompt abstraction engine (modeled on 9-grid emoji prompts).

Separates:
  - Stable master template (`pet_passcode_prompt.txt`): pet identity fidelity + 58mm circular
    badge/avatar composition & safety constraints.
  - Configurable passcode library (`pet_passcode_library.json`, or override via
    `MINIPROGRAM_PASSCODE_LIBRARY_PATH`): maps user passcodes (e.g. "春节口令") to
    curated scene pools, optional captions, validity windows, daily limits, and provider choice.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import secrets
from typing import Any

ROOT = Path(__file__).resolve().parent
DEFAULT_TEMPLATE_PATH = ROOT / "pet_passcode_prompt.txt"
DEFAULT_LIBRARY_PATH = ROOT / "pet_passcode_library.json"

PASSCODE_MARKER = "【口令主题定制】"
PASSCODE_MAX_LENGTH = 64


def normalize_passcode(raw: Any) -> str:
    text = re.sub(r"\s+", "", str(raw if raw is not None else "")).strip()
    return text.casefold()


def load_template() -> str:
    return DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8")


def load_library() -> list[dict[str, Any]]:
    custom = os.getenv("MINIPROGRAM_PASSCODE_LIBRARY_PATH", "").strip()
    path = Path(custom) if custom else DEFAULT_LIBRARY_PATH
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        items = raw.get("passcodes") or []
    elif isinstance(raw, list):
        items = raw
    else:
        items = []
    return [item for item in items if isinstance(item, dict) and item.get("id") and item.get("passcode")]


def _parse_iso_dt(value: Any) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_within_window(entry: dict[str, Any], now: datetime | None = None) -> bool:
    current = now or datetime.now(timezone.utc)
    if not entry.get("active", True):
        return False
    starts_at = _parse_iso_dt(entry.get("starts_at"))
    ends_at = _parse_iso_dt(entry.get("ends_at"))
    if starts_at and current < starts_at:
        return False
    if ends_at and current > ends_at:
        return False
    return True


def resolve_passcode(raw_passcode: Any, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Resolve an input passcode (or alias) to an active passcode entry; returns None if unmatched/expired."""
    key = normalize_passcode(raw_passcode)
    if not key or len(key) > PASSCODE_MAX_LENGTH:
        return None
    for entry in load_library():
        candidates = [entry.get("passcode"), entry.get("id"), *(entry.get("aliases") or [])]
        if any(normalize_passcode(c) == key for c in candidates if c):
            if _is_within_window(entry, now=now):
                return entry
            return None
    return None


def effective_provider(entry: dict[str, Any]) -> str:
    """Resolve generation provider ('seedream' or 'chengwu') with optional env override."""
    override = os.getenv("MINIPROGRAM_PASSCODE_PROVIDER", "").strip().lower()
    if override in ("seedream", "chengwu", "aladdin"):
        return override
    provider = str(entry.get("provider") or "seedream").strip().lower()
    return provider if provider in ("seedream", "chengwu", "aladdin") else "seedream"


def effective_daily_limit(entry: dict[str, Any]) -> int:
    override = os.getenv("MINIPROGRAM_PASSCODE_DAILY_LIMIT", "").strip()
    if override:
        try:
            return max(0, int(override))
        except ValueError:
            pass
    try:
        return max(0, int(entry.get("daily_limit", 10)))
    except (TypeError, ValueError):
        return 10


def build_passcode_prompt(
    entry: dict[str, Any],
    *,
    rng: Any = None,
) -> tuple[str, dict[str, Any]]:
    """Compile a full image-generation prompt from master template + randomly drawn scene."""
    chooser = rng if rng is not None else secrets.SystemRandom()
    mode = entry.get("creation_mode", "scenes")
    if mode == "free":
        prompt = str(entry.get("free_prompt") or "").strip()
        if not prompt:
            raise ValueError("自由创作提示词未配置")
        return PASSCODE_MARKER + prompt, {
            "passcode_id": entry["id"],
            "theme_name": entry.get("theme_name") or entry["passcode"],
            "scene_name": "", "caption": "",
            "provider": effective_provider(entry),
        }
    if mode != "scenes":
        raise ValueError("未知口令创作模式")
    scenes = [s for s in (entry.get("scenes") or []) if isinstance(s, dict)]
    if not scenes:
        raise ValueError("口令主题场景未配置")
    scene = chooser.choice(scenes)

    theme_lines = [
        f"主题名称：{entry.get('theme_name') or entry.get('passcode')}",
        f"画面子场景：{scene.get('name') or ''}",
        f"艺术风格：{scene.get('style') or ''}",
        f"服饰与装饰：{scene.get('costume') or ''}",
        f"姿态与互动：{scene.get('action') or ''}",
        f"背景氛围：{scene.get('background') or ''}",
    ]
    theme_block = "\n".join(line for line in theme_lines if not line.endswith("："))

    captions = [str(c).strip() for c in (entry.get("captions") or []) if str(c).strip()]
    chosen_caption = ""
    if entry.get("show_caption") and captions:
        chosen_caption = chooser.choice(captions)
        caption_block = (
            f"文字要求：画面下方仅呈现这一句喜庆书法短句：“{chosen_caption}”，"
            "字体清晰高级、不遮挡宠物面部，除该短句外禁止添加任何其他文字或水印。"
        )
    else:
        caption_block = (
            "文字要求：除道具本身极简传统“福”字纹样外，画面不要额外添加标语、水印、字母或杂乱文字。"
        )

    compiled = (
        PASSCODE_MARKER
        + load_template()
        .replace("{{theme_block}}", theme_block)
        .replace("{{caption_block}}", caption_block)
    )
    meta = {
        "passcode_id": entry["id"],
        "theme_name": entry.get("theme_name") or entry["passcode"],
        "scene_name": scene.get("name") or "",
        "caption": chosen_caption,
        "provider": effective_provider(entry),
    }
    return compiled, meta


def validate_passcode_public(raw_passcode: Any, *, now: datetime | None = None) -> dict[str, Any]:
    """Public-safe validation result (never reveals prompt text or other unlisted passcodes)."""
    if not normalize_passcode(raw_passcode):
        return {"ok": True, "valid": False, "error": "请输入口令"}
    entry = resolve_passcode(raw_passcode, now=now)
    if not entry:
        return {"ok": True, "valid": False, "error": "口令无效或活动已结束"}
    return {
        "ok": True,
        "valid": True,
        "passcode_id": entry["id"],
        "theme_name": entry.get("theme_name") or entry["passcode"],
        "description": entry.get("description") or "",
        "provider": effective_provider(entry),
    }
