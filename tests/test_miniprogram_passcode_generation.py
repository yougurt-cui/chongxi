"""Unit & route tests for Requirement 71 (passcode-triggered custom avatar generation)."""
from __future__ import annotations

import base64
from datetime import datetime, timezone
from io import BytesIO
import json
import os
import random
import tempfile
import threading
from types import SimpleNamespace
import unittest

from services import miniprogram_passcode_prompts as passcode_prompts

try:
    from flask import Flask
    from PIL import Image
    from api import miniprogram_image_generation_api as gen_api
    from services import chengwu_pet_badge as badge
    from services import miniprogram_image_generation_service as gen_svc

    HAS_APP_DEPS = True
except ImportError:
    HAS_APP_DEPS = False


def _sample_photo() -> bytes:
    out = BytesIO()
    Image.new("RGB", (80, 80), "orange").save(out, "PNG")
    return out.getvalue()


class TestPasscodePromptEngine(unittest.TestCase):
    def test_normalize_and_resolve_default_spring_festival(self):
        self.assertEqual(passcode_prompts.normalize_passcode("  春节 口令 "), "春节口令")
        entry = passcode_prompts.resolve_passcode("春节口令")
        self.assertIsNotNone(entry)
        self.assertEqual(entry["id"], "spring-festival")

        # Alias matching (ignoring spaces/case)
        for alias in ("春节", "新年口令", "新春口令", "SPRING-FESTIVAL"):
            matched = passcode_prompts.resolve_passcode(alias)
            self.assertIsNotNone(matched, f"alias failed: {alias}")
            self.assertEqual(matched["id"], "spring-festival")

        self.assertIsNone(passcode_prompts.resolve_passcode("不存在的口令"))

    def test_new_passphrases_and_punctuation_variants(self):
        for phrase in ("锄禾日当午，小猫胖成虎", "锄禾日当午,小猫胖成虎", "锄禾日当午小猫胖成虎"):
            self.assertEqual(passcode_prompts.resolve_passcode(phrase)["id"], "spring-festival")
        for phrase in ("天王盖地虎，小猫二百五", "天王盖地虎,小猫二百五", "天王盖地虎小猫二百五"):
            self.assertEqual(passcode_prompts.resolve_passcode(phrase)["id"], "freehand-pet")

    def test_compile_prompt_from_master_template(self):
        entry = passcode_prompts.resolve_passcode("春节口令")
        compiled, meta = passcode_prompts.build_passcode_prompt(entry, rng=random.Random(7))
        self.assertTrue(compiled.startswith(passcode_prompts.PASSCODE_MARKER))
        self.assertNotIn("{{theme_block}}", compiled)
        self.assertNotIn("{{caption_block}}", compiled)
        self.assertIn("新春贺岁", compiled)
        self.assertIn("58mm", compiled)
        self.assertEqual(meta["passcode_id"], "spring-festival")
        self.assertTrue(meta["scene_name"])

    def test_freehand_passcode_uses_free_creation_without_spring_scenes(self):
        entry = passcode_prompts.resolve_passcode("简笔画口令")
        self.assertEqual(entry["id"], "freehand-pet")
        self.assertEqual(entry["daily_limit"], 20)
        compiled, meta = passcode_prompts.build_passcode_prompt(entry)
        self.assertIn("自由构思", compiled)
        self.assertIn("彩色手绘简笔画", compiled)
        self.assertNotIn("新春贺岁", compiled)
        self.assertNotIn("福”字", compiled)
        self.assertEqual(meta["scene_name"], "")
        self.assertTrue(passcode_prompts.validate_passcode_public("宠物简笔画")["valid"])

    def test_validate_passcode_public_never_exposes_prompt(self):
        ok_res = passcode_prompts.validate_passcode_public("春节口令")
        self.assertTrue(ok_res["ok"])
        self.assertTrue(ok_res["valid"])
        self.assertEqual(ok_res["theme_name"], "新春贺岁")
        self.assertNotIn("prompt", ok_res)
        self.assertNotIn("scenes", ok_res)

        bad_res = passcode_prompts.validate_passcode_public("随便乱输")
        self.assertTrue(bad_res["ok"])
        self.assertFalse(bad_res["valid"])
        self.assertIn("无效", bad_res["error"])

    def test_custom_library_window_and_env_overrides(self):
        custom_lib = {
            "passcodes": [
                {
                    "id": "limited-event",
                    "passcode": "端午口令",
                    "theme_name": "端午安康",
                    "active": True,
                    "starts_at": "2026-06-01T00:00:00Z",
                    "ends_at": "2026-06-30T23:59:59Z",
                    "provider": "seedream",
                    "daily_limit": 3,
                    "show_caption": True,
                    "captions": ["端午安康"],
                    "scenes": [
                        {
                            "name": "龙舟萌宠",
                            "style": "国风插画",
                            "costume": "小香囊",
                            "action": "坐姿微笑",
                            "background": "清雅竹叶",
                        }
                    ],
                }
            ]
        }
        with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as fp:
            json.dump(custom_lib, fp, ensure_ascii=False)
            tmp_path = fp.name

        old_lib = os.environ.get("MINIPROGRAM_PASSCODE_LIBRARY_PATH")
        old_prov = os.environ.get("MINIPROGRAM_PASSCODE_PROVIDER")
        try:
            os.environ["MINIPROGRAM_PASSCODE_LIBRARY_PATH"] = tmp_path
            inside = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
            outside = datetime(2026, 7, 1, 0, 0, tzinfo=timezone.utc)

            entry = passcode_prompts.resolve_passcode("端午口令", now=inside)
            self.assertIsNotNone(entry)
            self.assertIsNone(passcode_prompts.resolve_passcode("端午口令", now=outside))

            compiled, meta = passcode_prompts.build_passcode_prompt(entry, rng=random.Random(1))
            self.assertIn("端午安康", compiled)
            self.assertEqual(meta["caption"], "端午安康")

            self.assertEqual(passcode_prompts.effective_provider(entry), "seedream")
            os.environ["MINIPROGRAM_PASSCODE_PROVIDER"] = "chengwu"
            self.assertEqual(passcode_prompts.effective_provider(entry), "chengwu")
        finally:
            if old_lib is None:
                os.environ.pop("MINIPROGRAM_PASSCODE_LIBRARY_PATH", None)
            else:
                os.environ["MINIPROGRAM_PASSCODE_LIBRARY_PATH"] = old_lib
            if old_prov is None:
                os.environ.pop("MINIPROGRAM_PASSCODE_PROVIDER", None)
            else:
                os.environ["MINIPROGRAM_PASSCODE_PROVIDER"] = old_prov
            os.unlink(tmp_path)


@unittest.skipUnless(HAS_APP_DEPS, "Flask/PIL/requests not installed in local python")
class TestPasscodeImageGenerationFlow(unittest.TestCase):
    def setUp(self):
        self.rows: dict[str, dict] = {}
        self.jobs: list = []
        self.calls: list = []
        self.today_count = 0

        self.saved = {
            "init_tables": gen_svc.init_tables,
            "_expire": gen_svc._expire,
            "get_image_config": gen_svc.get_image_config,
            "_slots": gen_svc._slots,
            "_find": gen_svc._find,
            "_insert": gen_svc._insert,
            "_update": gen_svc._update,
            "_count_today_passcode_tasks": gen_svc._count_today_passcode_tasks,
            "_executor": gen_svc._executor,
            "requests_post": gen_svc.requests.post,
            "upload_moment_image": gen_svc.upload_moment_image,
            "require_user_by_token": gen_api.require_user_by_token,
            "badge_requests_request": badge.requests.request,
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
                self.rows[task_id].update(status=status, **kw)

        gen_svc._find = find
        gen_svc._insert = insert
        gen_svc._update = update
        gen_svc._count_today_passcode_tasks = lambda user_id: self.today_count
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

        gen_svc.requests.post = fake_post
        gen_svc.upload_moment_image = lambda image, **kw: {
            "ok": True,
            "item": {"url": "/api/miniprogram/moment-images/passcode-out.jpg"},
        }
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
        gen_svc._count_today_passcode_tasks = self.saved["_count_today_passcode_tasks"]
        gen_svc._executor = self.saved["_executor"]
        gen_svc.requests.post = self.saved["requests_post"]
        gen_svc.upload_moment_image = self.saved["upload_moment_image"]
        gen_api.require_user_by_token = self.saved["require_user_by_token"]
        badge.requests.request = self.saved["badge_requests_request"]
        os.environ.pop("MINIPROGRAM_PASSCODE_PROVIDER", None)

    def test_validate_endpoint_and_prompts_flag(self):
        r_meta = self.client.get("/api/miniprogram/image-generations/prompts")
        self.assertEqual(r_meta.status_code, 200)
        self.assertTrue(r_meta.get_json()["passcode_mode_enabled"])

        r_val = self.client.post(
            "/api/miniprogram/image-generations/passcodes/validate",
            json={"passcode": "春节口令"},
        )
        self.assertEqual(r_val.status_code, 200)
        body = r_val.get_json()
        self.assertTrue(body["valid"])
        self.assertEqual(body["theme_name"], "新春贺岁")
        self.assertNotIn("prompt", body)

        r_bad = self.client.post(
            "/api/miniprogram/image-generations/passcodes/validate",
            json={"passcode": "错误口令"},
        )
        self.assertFalse(r_bad.get_json()["valid"])

    def test_explicit_passcode_submission_compiles_and_strips_marker(self):
        resp = self.client.post(
            "/api/miniprogram/image-generations",
            headers={"Authorization": "Bearer alice"},
            data={
                "image": (BytesIO(_sample_photo()), "pet.png"),
                "passcode": "春节口令",
                "request_id": "passcode_req_0001",
            },
        )
        self.assertEqual(resp.status_code, 202)
        item = resp.get_json()["item"]
        self.assertNotIn("prompt", item)
        self.assertEqual(len(self.jobs), 1)

        fn, args = self.jobs.pop()
        fn(*args)
        sent_prompt = self.calls[0][1]["json"]["prompt"]
        self.assertFalse(sent_prompt.startswith(passcode_prompts.PASSCODE_MARKER))
        self.assertIn("新春贺岁", sent_prompt)
        self.assertIn("58mm", sent_prompt)

        polled = self.client.get(
            f"/api/miniprogram/image-generations/{item['id']}",
            headers={"Authorization": "Bearer alice"},
        )
        self.assertEqual(polled.get_json()["item"]["status"], "succeeded")
        self.assertTrue(polled.get_json()["item"]["image_url"].endswith("passcode-out.jpg"))

    def test_prompt_field_backwards_compatible_passcode_expansion(self):
        resp = self.client.post(
            "/api/miniprogram/image-generations",
            headers={"Authorization": "Bearer alice"},
            data={
                "image": (BytesIO(_sample_photo()), "pet.png"),
                "prompt": "春节口令",
                "request_id": "passcode_compat_1",
            },
        )
        self.assertEqual(resp.status_code, 202)
        fn, args = self.jobs.pop()
        fn(*args)
        sent_prompt = self.calls[0][1]["json"]["prompt"]
        self.assertIn("新春贺岁", sent_prompt)

    def test_invalid_passcode_and_daily_limit(self):
        r_bad = self.client.post(
            "/api/miniprogram/image-generations",
            headers={"Authorization": "Bearer alice"},
            data={
                "image": (BytesIO(_sample_photo()), "pet.png"),
                "passcode": "无效口令",
                "request_id": "passcode_bad_0001",
            },
        )
        self.assertEqual(r_bad.status_code, 400)

        self.today_count = 20
        r_limit = self.client.post(
            "/api/miniprogram/image-generations",
            headers={"Authorization": "Bearer alice"},
            data={
                "image": (BytesIO(_sample_photo()), "pet.png"),
                "passcode": "春节口令",
                "request_id": "passcode_lim_0001",
            },
        )
        self.assertEqual(r_limit.status_code, 429)

    def test_chengwu_submit_prompt_targets_pet_badge_endpoint(self):
        captured = {}

        class _CWResp:
            status_code = 200
            headers = {"Retry-After": "4"}

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def json(self):
                return {"id": "cw_receipt_123"}

        def fake_cw_request(method, url, **kw):
            captured["method"] = method
            captured["url"] = url
            captured["kw"] = kw
            return _CWResp()

        badge.requests.request = fake_cw_request
        old_key = os.environ.get("CHENGWU_API_KEY")
        os.environ["CHENGWU_API_KEY"] = "cw-test-key"
        try:
            receipt, delay = badge.submit_prompt(
                _sample_photo(),
                "新春贺岁主题提示词",
                "a" * 32,
                style="naive-hand-drawn",
                mode="prompt",
            )
            self.assertEqual(receipt, "cw_receipt_123")
            self.assertEqual(delay, 4)
            self.assertEqual(captured["method"], "POST")
            self.assertEqual(captured["url"], "https://www.chengwuos.shop/v1/templates/pet-badge")
            self.assertEqual(captured["kw"]["data"]["prompt"], "新春贺岁主题提示词")
            self.assertEqual(captured["kw"]["data"]["style"], "naive-hand-drawn")
            self.assertEqual(captured["kw"]["headers"]["Idempotency-Key"], "a" * 32)
        finally:
            if old_key is None:
                os.environ.pop("CHENGWU_API_KEY", None)
            else:
                os.environ["CHENGWU_API_KEY"] = old_key


if __name__ == "__main__":
    unittest.main()
