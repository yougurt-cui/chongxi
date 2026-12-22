"""Unit & route tests for Requirement 72 Part 2 (pet neuter certificate generation & storage)."""
from __future__ import annotations

from datetime import date
from io import BytesIO
from typing import Any
import unittest

from services import miniprogram_pet_certificate_service as cert_svc

try:
    from flask import Flask
    from PIL import Image
    import pymysql  # noqa: F401
    from api import miniprogram_api as mp_api

    HAS_APP_DEPS = True
except ImportError:
    HAS_APP_DEPS = False


class _FakeCursor:
    def __init__(self, store: dict[str, Any]):
        self.store = store
        self._one: Any = None
        self._many: list[Any] = []
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        norm = " ".join(sql.split())
        self._one = None
        self._many = []
        self.rowcount = 0

        if norm.startswith("CREATE TABLE IF NOT EXISTS") or norm.startswith("ALTER TABLE"):
            return
        if norm.startswith(f"SHOW TABLES LIKE '{cert_svc.PROFILE_TABLE}'"):
            self._one = {"t": cert_svc.PROFILE_TABLE}
            return
        if norm.startswith(f"SHOW COLUMNS FROM {cert_svc.PROFILE_TABLE}"):
            self._many = [{"Field": "neutered"}, {"Field": "neutered_date"}]
            return

        # Select pet profile
        if norm.startswith(f"SELECT * FROM {cert_svc.PROFILE_TABLE} WHERE id=%s AND user_id=%s AND status='active'"):
            pid, uid = str(params[0]), str(params[1])
            row = self.store["profiles"].get(pid)
            self._one = dict(row) if (row and row["user_id"] == uid and row.get("status", "active") == "active") else None
            return

        # Select existing cert by (user_id, profile_id, certificate_type)
        if norm.startswith(f"SELECT id FROM {cert_svc.CERT_TABLE} WHERE user_id=%s AND profile_id=%s AND certificate_type=%s"):
            uid, pid, ctype = str(params[0]), str(params[1]), str(params[2])
            found = next(
                (
                    {"id": c["id"]}
                    for c in self.store["certs"].values()
                    if c["user_id"] == uid and c["profile_id"] == pid and c["certificate_type"] == ctype
                ),
                None,
            )
            self._one = found
            return

        # Insert cert
        if norm.startswith(f"INSERT INTO {cert_svc.CERT_TABLE}"):
            (
                cid,
                uid,
                pid,
                ctype,
                pet_name,
                pet_avatar_url,
                event_date,
                image_url,
                meta_json,
                created_at,
                updated_at,
            ) = params
            self.store["certs"][cid] = {
                "id": cid,
                "user_id": uid,
                "profile_id": pid,
                "certificate_type": ctype,
                "pet_name": pet_name,
                "pet_avatar_url": pet_avatar_url,
                "event_date": event_date,
                "image_url": image_url,
                "meta_json": meta_json,
                "created_at": created_at,
                "updated_at": updated_at,
            }
            self.rowcount = 1
            return

        # Update cert
        if norm.startswith(f"UPDATE {cert_svc.CERT_TABLE} SET"):
            pet_name, pet_avatar_url, event_date, image_url, meta_json, updated_at, cid, uid = params
            row = self.store["certs"].get(str(cid))
            if row and row["user_id"] == str(uid):
                row.update(
                    pet_name=pet_name,
                    pet_avatar_url=pet_avatar_url,
                    event_date=event_date,
                    image_url=image_url,
                    meta_json=meta_json,
                    updated_at=updated_at,
                )
                self.rowcount = 1
            return

        # Sync profile neutered + neutered_date
        if norm.startswith(f"UPDATE {cert_svc.PROFILE_TABLE} SET neutered=1, neutered_date=%s"):
            event_date, updated_at, pid, uid = params
            row = self.store["profiles"].get(str(pid))
            if row and row["user_id"] == str(uid):
                row["neutered"] = 1
                row["neutered_date"] = event_date
                row["updated_at"] = updated_at
                self.rowcount = 1
            return

        # Select cert by id + user_id
        if norm.startswith(f"SELECT * FROM {cert_svc.CERT_TABLE} WHERE id=%s AND user_id=%s"):
            cid, uid = str(params[0]), str(params[1])
            row = self.store["certs"].get(cid)
            self._one = dict(row) if (row and row["user_id"] == uid) else None
            return

        # List certs
        if norm.startswith(f"SELECT * FROM {cert_svc.CERT_TABLE} WHERE"):
            where = norm.split(" WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
            parts = [p.strip() for p in where.split(" AND ")]
            limit = int(params[-1])
            filter_vals = params[:-1]
            rows = list(self.store["certs"].values())
            for part, val in zip(parts, filter_vals):
                col = part.split("=", 1)[0].strip()
                rows = [r for r in rows if r.get(col) == val]
            rows.sort(key=lambda r: r["updated_at"], reverse=True)
            self._many = [dict(r) for r in rows[:limit]]
            return

        raise AssertionError(f"Unhandled SQL: {norm}")

    def fetchone(self):
        return self._one

    def fetchall(self):
        return list(self._many)


class _FakeConn:
    def __init__(self, store: dict[str, Any]):
        self.store = store
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def cursor(self):
        return _FakeCursor(self.store)

    def commit(self):
        self.committed = True


def _make_store():
    store = {"profiles": {}, "certs": {}}
    return store, (lambda: _FakeConn(store))


class TestPetCertificateValidation(unittest.TestCase):
    def test_date_and_type_parsing(self):
        self.assertEqual(cert_svc.parse_event_date("2026-12-18"), date(2026, 12, 18))
        self.assertEqual(cert_svc.parse_event_date("2026年12月18日"), date(2026, 12, 18))
        self.assertEqual(cert_svc.parse_event_date("2026/12/18"), date(2026, 12, 18))
        self.assertEqual(cert_svc.format_chinese_date(date(2026, 12, 18)), "2026 年 12 月 18 日")
        with self.assertRaises(ValueError):
            cert_svc.parse_event_date("not-a-date")

        self.assertEqual(cert_svc.normalize_certificate_type("neuter"), "neuter")
        self.assertEqual(cert_svc.normalize_certificate_type("绝育证书"), "neuter")
        with self.assertRaises(ValueError):
            cert_svc.normalize_certificate_type("unknown-cert")

        types = cert_svc.list_certificate_types()
        self.assertTrue(types["ok"])
        self.assertEqual(types["items"][0]["id"], "neuter")
        self.assertEqual(types["items"][0]["name"], "绝育证书")


@unittest.skipUnless(HAS_APP_DEPS, "Flask/PIL/pymysql not installed in local python")
class TestPetCertificateServiceAndRoutes(unittest.TestCase):
    def _sample_avatar_png(self) -> bytes:
        out = BytesIO()
        Image.new("RGB", (300, 300), (190, 145, 105)).save(out, "JPEG")
        return out.getvalue()

    def test_render_certificate_png_with_and_without_avatar(self):
        for avatar in (self._sample_avatar_png(), None):
            png = cert_svc.render_certificate_png(
                pet_name="奶糖",
                event_date=date(2026, 12, 18),
                certificate_type="neuter",
                avatar_bytes=avatar,
            )
            self.assertGreater(len(png), 15000)
            with Image.open(BytesIO(png)) as img:
                self.assertEqual(img.format, "PNG")
                self.assertEqual(img.size, (960, 1200))

    def test_create_update_sync_profile_and_ownership(self):
        store, factory = _make_store()
        pid = "1" * 32
        store["profiles"][pid] = {
            "id": pid,
            "user_id": "u_alice",
            "name": "奶糖",
            "animal_type": "cat",
            "breed": "布偶猫",
            "avatar_url": "",
            "avatar_image_id": "",
            "neutered": 0,
            "neutered_date": None,
            "status": "active",
        }

        uploaded_images: list[bytes] = []

        def fake_uploader(png: bytes, uid: str, cid: str) -> str:
            uploaded_images.append(png)
            return f"/api/miniprogram/moment-images/cert_{len(uploaded_images)}.png"

        # Another user cannot issue certificate for Alice's pet
        with self.assertRaises(LookupError):
            cert_svc.create_or_update_pet_certificate(
                "u_bob",
                {"profile_id": pid, "event_date": "2026-12-18"},
                conn_factory=factory,
                avatar_loader=lambda u, p: None,
                image_uploader=fake_uploader,
            )

        # Create certificate
        created = cert_svc.create_or_update_pet_certificate(
            "u_alice",
            {"profile_id": pid, "event_date": "2026-12-18"},
            conn_factory=factory,
            avatar_loader=lambda u, p: self._sample_avatar_png(),
            image_uploader=fake_uploader,
        )
        self.assertTrue(created["ok"])
        self.assertTrue(created["created"])
        cert = created["certificate"]
        self.assertEqual(cert["pet_name"], "奶糖")
        self.assertEqual(cert["event_date"], "2026-12-18")
        self.assertEqual(cert["image_url"], "/api/miniprogram/moment-images/cert_1.png")

        # Profile neutered & neutered_date synced
        self.assertEqual(store["profiles"][pid]["neutered"], 1)
        self.assertEqual(store["profiles"][pid]["neutered_date"], date(2026, 12, 18))

        # Edit date & regenerate updates existing record cleanly
        updated = cert_svc.create_or_update_pet_certificate(
            "u_alice",
            {"profile_id": pid, "neutered_date": "2026-12-20"},
            conn_factory=factory,
            avatar_loader=lambda u, p: None,
            image_uploader=fake_uploader,
        )
        self.assertFalse(updated["created"])
        self.assertEqual(updated["certificate"]["id"], cert["id"])
        self.assertEqual(updated["certificate"]["event_date"], "2026-12-20")
        self.assertEqual(updated["certificate"]["image_url"], "/api/miniprogram/moment-images/cert_2.png")
        self.assertEqual(store["profiles"][pid]["neutered_date"], date(2026, 12, 20))

        # List & get
        listed = cert_svc.list_user_pet_certificates("u_alice", profile_id=pid, conn_factory=factory)
        self.assertEqual(len(listed["items"]), 1)
        detail = cert_svc.get_user_pet_certificate("u_alice", cert["id"], conn_factory=factory)
        self.assertEqual(detail["certificate"]["event_date"], "2026-12-20")

    def test_routes_end_to_end(self):
        store, factory = _make_store()
        pid = "2" * 32
        store["profiles"][pid] = {
            "id": pid,
            "user_id": "u_alice",
            "name": "糯米",
            "animal_type": "cat",
            "breed": "英短",
            "avatar_url": "",
            "avatar_image_id": "",
            "neutered": None,
            "neutered_date": None,
            "status": "active",
        }

        orig_connect = cert_svc._connect
        orig_upload = cert_svc._upload_certificate_image
        orig_auth = mp_api.require_user_by_token
        cert_svc._connect = factory
        cert_svc._schema_ready = False
        cert_svc._upload_certificate_image = lambda png, *, user_id, cert_id: f"/api/miniprogram/moment-images/{cert_id}.png"
        mp_api.require_user_by_token = lambda tok: {"id": "u_alice"} if tok == "tok_alice" else (_ for _ in ()).throw(PermissionError())

        try:
            app = Flask(__name__)
            app.register_blueprint(mp_api.miniprogram_api)
            client = app.test_client()

            r_types = client.get("/api/miniprogram/pet-certificates/types")
            self.assertEqual(r_types.status_code, 200)
            self.assertEqual(r_types.get_json()["items"][0]["id"], "neuter")

            # Unauthenticated -> 401
            self.assertEqual(client.post("/api/miniprogram/pet-certificates", json={}).status_code, 401)
            self.assertEqual(client.get("/api/miniprogram/pet-certificates").status_code, 401)

            headers = {"Authorization": "Bearer tok_alice"}
            r_create = client.post(
                "/api/miniprogram/pet-certificates",
                headers=headers,
                json={"profile_id": pid, "event_date": "2026-12-18"},
            )
            self.assertEqual(r_create.status_code, 201)
            cid = r_create.get_json()["certificate"]["id"]

            r_update = client.post(
                "/api/miniprogram/pet-certificates",
                headers=headers,
                json={"profile_id": pid, "event_date": "2026-12-19"},
            )
            self.assertEqual(r_update.status_code, 200)
            self.assertEqual(r_update.get_json()["certificate"]["id"], cid)

            r_list = client.get("/api/miniprogram/pet-certificates", headers=headers)
            self.assertEqual(r_list.status_code, 200)
            self.assertEqual(len(r_list.get_json()["items"]), 1)

            r_detail = client.get(f"/api/miniprogram/pet-certificates/{cid}", headers=headers)
            self.assertEqual(r_detail.status_code, 200)
            self.assertEqual(r_detail.get_json()["certificate"]["pet_name"], "糯米")
        finally:
            cert_svc._connect = orig_connect
            cert_svc._upload_certificate_image = orig_upload
            mp_api.require_user_by_token = orig_auth


if __name__ == "__main__":
    unittest.main()
