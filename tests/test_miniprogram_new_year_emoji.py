"""Unit & integration tests for Requirement 72 Part 1 (New Year 9-grid pet emoji)."""
from __future__ import annotations

import base64
from io import BytesIO
import json
from pathlib import Path
import struct
import threading
from types import SimpleNamespace
import unittest

ROOT = Path(__file__).resolve().parents[1] / "services"

try:
    from flask import Flask
    from PIL import Image
    from api import miniprogram_image_generation_api as gen_api
    from services import miniprogram_image_generation_service as gen_svc
    from services import miniprogram_pet_emoji as pet_emoji

    HAS_APP_DEPS = True
except ImportError:
    HAS_APP_DEPS = False


def _read_ttf_cmap(path: Path) -> set[str]:
    data = path.read_bytes()
    num_tables = struct.unpack(">H", data[4:6])[0]
    cmap_off = None
    for i in range(num_tables):
        tag, _, off, _ = struct.unpack(">4sIII", data[12 + i * 16 : 28 + i * 16])
        if tag == b"cmap":
            cmap_off = off
            break
    assert cmap_off is not None
    _, num_sub = struct.unpack(">HH", data[cmap_off : cmap_off + 4])
    chars: set[str] = set()
    for i in range(num_sub):
        _, _, sub_off = struct.unpack(">HHI", data[cmap_off + 4 + i * 8 : cmap_off + 12 + i * 8])
        st = cmap_off + sub_off
        fmt = struct.unpack(">H", data[st : st + 2])[0]
        if fmt == 4:
            seg_count = struct.unpack(">H", data[st + 6 : st + 8])[0] // 2
            end_codes = struct.unpack(f">{seg_count}H", data[st + 14 : st + 14 + 2 * seg_count])
            start_codes = struct.unpack(
                f">{seg_count}H", data[st + 16 + 2 * seg_count : st + 16 + 4 * seg_count]
            )
            for s, e in zip(start_codes, end_codes):
                if s != 0xFFFF:
                    for cp in range(s, e + 1):
                        chars.add(chr(cp))
        elif fmt == 12:
            n_groups = struct.unpack(">I", data[st + 12 : st + 16])[0]
            for g in range(n_groups):
                s, e, _ = struct.unpack(">III", data[st + 16 + g * 12 : st + 28 + g * 12])
                for cp in range(s, e + 1):
                    chars.add(chr(cp))
    return chars


def _sample_photo() -> bytes:
    out = BytesIO()
    Image.new("RGB", (120, 120), "orange").save(out, "PNG")
    return out.getvalue()


class TestNewYearEmojiLibrary(unittest.TestCase):
    def test_library_structure_and_font_coverage(self):
        lib = json.loads((ROOT / "pet_new_year_emoji_library.json").read_text(encoding="utf-8"))
        self.assertGreaterEqual(len(lib), 9)
        font_chars = _read_ttf_cmap(ROOT / "assets" / "fonts" / "ZCOOLKuaiLe-Regular.ttf")
        for category, item in lib.items():
            self.assertTrue(item.get("actions"), f"{category} missing actions")
            self.assertGreaterEqual(len(item.get("captions") or []), 8, f"{category} too few captions")
            self.assertTrue(item.get("visual_direction"), f"{category} missing visual_direction")
            for caption in item["captions"]:
                missing = [ch for ch in caption if ch not in font_chars]
                self.assertEqual(missing, [], f"Font missing chars in {category}/{caption}: {missing}")


@unittest.skipUnless(HAS_APP_DEPS, "Flask/PIL/numpy not installed in local python")
class TestNewYearEmojiFlow(unittest.TestCase):
    def setUp(self):
        self.rows: dict[str, dict] = {}
        self.jobs: list = []
        self.calls: list = []
        self.make_emoji_calls: list = []

        self.saved = {
            "init_tables": gen_svc.init_tables,
            "_expire": gen_svc._expire,
            "get_image_config": gen_svc.get_image_config,
            "_slots": gen_svc._slots,
            "_find": gen_svc._find,
            "_insert": gen_svc._insert,
            "_update": gen_svc._update,
            "_executor": gen_svc._executor,
            "requests_post": gen_svc.requests.post,
            "upload_moment_image": gen_svc.upload_moment_image,
            "make_emoji": pet_emoji.make_emoji,
            "require_user_by_token": gen_api.require_user_by_token,
        }

        gen_svc.init_tables = lambda: None
        gen_svc._expire = lambda user_id: None
        gen_svc.get_image_config = lambda: {
            "api_key": "test-key",
            "model": "doubao-seedream-5-5-261028",
            "base_url": "https://ark.test/api/v3",
        }
        gen_svc._slots = threading.BoundedSemaphore(4)

        def find(user, *, task_id=None, request_id=None):
            return next(
                (
                    r.copy()
                    for r in self.rows.values()
                    if r["user_id"] == user and (r["id"] == task_id if task_id else r["request_id"] == request_id)
                ),
                None,
            )

        def insert(row):
            self.rows[row["id"]] = row.copy()

        def update(task_id, status, **kw):
            if self.rows[task_id]["status"] in ("pending", "generating"):
                if kw.get("emoji_items") is not None:
                    kw["emoji_items_json"] = json.dumps(kw.pop("emoji_items"), ensure_ascii=False)
                self.rows[task_id].update(status=status, **kw)

        gen_svc._find = find
        gen_svc._insert = insert
        gen_svc._update = update
        gen_svc._executor = SimpleNamespace(submit=lambda fn, *args: self.jobs.append((fn, args)))

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def raise_for_status(self):
                return None

            def json(self):
                return {"data": [{"b64_json": base64.b64encode(_sample_photo()).decode()}]}

        def fake_post(url, **kw):
            self.calls.append((url, kw))
            return _Resp()

        def fake_make_emoji(sheet, with_caption=True, reference_bytes=None, theme=None):
            self.make_emoji_calls.append({"with_caption": with_caption, "theme": theme})
            return [{"caption": f"新年快乐{i}" if with_caption else "", "png": _sample_photo()} for i in range(1, 10)]

        gen_svc.requests.post = fake_post
        gen_svc.upload_moment_image = lambda image, **kw: {
            "ok": True,
            "item": {"url": f"/api/miniprogram/moment-images/{image.filename}"},
        }
        pet_emoji.make_emoji = fake_make_emoji
        gen_api.require_user_by_token = lambda tok: {"id": tok}

        app = Flask(__name__)
        app.register_blueprint(gen_api.image_generation_api)
        self.client = app.test_client()

    def tearDown(self):
        gen_svc.init_tables = self.saved["init_tables"]
        gen_svc._expire = self.saved["_expire"]
        gen_svc.get_image_config = self.saved["get_image_config"]
        gen_svc._slots = self.saved["_slots"]
        gen_svc._find = self.saved["_find"]
        gen_svc._insert = self.saved["_insert"]
        gen_svc._update = self.saved["_update"]
        gen_svc._executor = self.saved["_executor"]
        gen_svc.requests.post = self.saved["requests_post"]
        gen_svc.upload_moment_image = self.saved["upload_moment_image"]
        pet_emoji.make_emoji = self.saved["make_emoji"]
        gen_api.require_user_by_token = self.saved["require_user_by_token"]

    def test_build_new_year_prompt_selects_nine_festive_items(self):
        prompt = pet_emoji.build_prompt(theme="new-year")
        self.assertTrue(prompt.startswith(pet_emoji.NEW_YEAR_MARKER))
        for idx in range(1, 10):
            self.assertIn(f"{idx}. 情绪：", prompt)
        self.assertIn("纯白背景", prompt)

    def test_prompts_lists_pet_new_year_and_full_flow_uses_doubao(self):
        meta = self.client.get("/api/miniprogram/image-generations/prompts").get_json()
        style_ids = [s["id"] for s in meta["badge_styles"]]
        self.assertIn("pet-new-year", style_ids)

        resp = self.client.post(
            "/api/miniprogram/image-generations",
            headers={"Authorization": "Bearer alice"},
            data={
                "image": (BytesIO(_sample_photo()), "cat.png"),
                "style": "pet-new-year",
                "request_id": "newyear_emoji_0001",
            },
        )
        self.assertEqual(resp.status_code, 202)
        task_id = resp.get_json()["item"]["id"]
        self.assertIsNone(resp.get_json()["item"]["image_url"])

        fn, args = self.jobs.pop()
        fn(*args)

        self.assertEqual(self.calls[0][1]["json"]["model"], gen_svc.BADGE_MODEL)
        self.assertTrue(self.calls[0][1]["json"]["prompt"].startswith(pet_emoji.NEW_YEAR_MARKER))
        self.assertEqual(self.make_emoji_calls[-1], {"with_caption": True, "theme": "new-year"})

        polled = self.client.get(
            f"/api/miniprogram/image-generations/{task_id}",
            headers={"Authorization": "Bearer alice"},
        ).get_json()["item"]
        self.assertEqual(polled["status"], "succeeded")
        self.assertIsNone(polled["image_url"])
        self.assertEqual(len(polled["emoji_items"]), 9)
        self.assertTrue(polled["emoji_items"][0]["caption"].startswith("新年快乐"))

    def test_pet_new_year_supports_without_caption(self):
        resp = self.client.post(
            "/api/miniprogram/image-generations",
            headers={"Authorization": "Bearer alice"},
            data={
                "image": (BytesIO(_sample_photo()), "cat.png"),
                "style": "pet-new-year",
                "with_caption": "false",
                "request_id": "newyear_nocap_0001",
            },
        )
        self.assertEqual(resp.status_code, 202)
        fn, args = self.jobs.pop()
        fn(*args)
        self.assertEqual(self.make_emoji_calls[-1], {"with_caption": False, "theme": "new-year"})


if __name__ == "__main__":
    unittest.main()
