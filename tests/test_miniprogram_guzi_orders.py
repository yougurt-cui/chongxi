"""Unit & route tests for Requirement 70 (activity address & physical guzi/fridge-magnet orders)."""
from __future__ import annotations

import re
import unittest
from typing import Any

from services import miniprogram_guzi_order_service as svc

try:
    from flask import Flask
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
        self.rowcount: int = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        normalized = " ".join(sql.split())
        self._one = None
        self._many = []
        self.rowcount = 0

        if normalized.startswith("CREATE TABLE IF NOT EXISTS"):
            return

        # Address upsert
        if normalized.startswith(f"INSERT INTO {svc.ADDRESS_TABLE}"):
            (
                activity_id,
                user_id,
                store_type,
                store_name,
                province,
                city,
                district,
                detail_address,
                recipient_name,
                phone,
                created_at,
                updated_at,
            ) = params
            key = (int(activity_id), str(user_id))
            existing = self.store["addresses"].get(key)
            if existing:
                existing.update(
                    store_type=store_type,
                    store_name=store_name,
                    province=province,
                    city=city,
                    district=district,
                    detail_address=detail_address,
                    recipient_name=recipient_name,
                    phone=phone,
                    updated_at=updated_at,
                )
            else:
                self.store["addr_seq"] += 1
                self.store["addresses"][key] = {
                    "id": self.store["addr_seq"],
                    "activity_id": int(activity_id),
                    "user_id": str(user_id),
                    "store_type": store_type,
                    "store_name": store_name,
                    "province": province,
                    "city": city,
                    "district": district,
                    "detail_address": detail_address,
                    "recipient_name": recipient_name,
                    "phone": phone,
                    "created_at": created_at,
                    "updated_at": updated_at,
                }
            self.rowcount = 1
            return

        # Address select
        if normalized.startswith(f"SELECT * FROM {svc.ADDRESS_TABLE} WHERE activity_id=%s AND user_id=%s"):
            key = (int(params[0]), str(params[1]))
            row = self.store["addresses"].get(key)
            self._one = dict(row) if row else None
            return

        # Image generation task lookup
        if normalized.startswith(f"SELECT id, user_id, status, image_url FROM {svc.IMAGE_GEN_TABLE}"):
            row = self.store["tasks"].get(str(params[0]))
            self._one = dict(row) if row else None
            return

        # Order select by (user_id, request_id)
        if normalized.startswith(f"SELECT * FROM {svc.ORDER_TABLE} WHERE user_id=%s AND request_id=%s"):
            uid, rid = str(params[0]), str(params[1])
            found = next(
                (dict(o) for o in self.store["orders"].values() if o["user_id"] == uid and o["request_id"] == rid),
                None,
            )
            self._one = found
            return

        # Order insert
        if normalized.startswith(f"INSERT INTO {svc.ORDER_TABLE}"):
            (
                order_id,
                user_id,
                activity_id,
                request_id,
                product_type,
                image_task_id,
                image_url,
                store_type,
                store_name,
                province,
                city,
                district,
                detail_address,
                recipient_name,
                phone,
                remark,
                created_at,
                updated_at,
            ) = params
            self.store["orders"][order_id] = {
                "id": order_id,
                "user_id": user_id,
                "activity_id": int(activity_id),
                "request_id": request_id,
                "product_type": product_type,
                "image_task_id": image_task_id,
                "image_url": image_url,
                "store_type": store_type,
                "store_name": store_name,
                "province": province,
                "city": city,
                "district": district,
                "detail_address": detail_address,
                "recipient_name": recipient_name,
                "phone": phone,
                "remark": remark,
                "status": "submitted",
                "tracking_no": None,
                "created_at": created_at,
                "updated_at": updated_at,
            }
            self.rowcount = 1
            return

        # Order select by id + user_id
        if normalized.startswith(f"SELECT * FROM {svc.ORDER_TABLE} WHERE id=%s AND user_id=%s"):
            row = self.store["orders"].get(str(params[0]))
            self._one = dict(row) if (row and row["user_id"] == str(params[1])) else None
            return

        # Order select by id
        if normalized.startswith(f"SELECT * FROM {svc.ORDER_TABLE} WHERE id=%s LIMIT 1"):
            row = self.store["orders"].get(str(params[0]))
            self._one = dict(row) if row else None
            return

        # Count / list queries on ORDER_TABLE
        if normalized.startswith(f"SELECT COUNT(*) AS c FROM {svc.ORDER_TABLE}"):
            rows = self._filter_orders(normalized, params)
            self._one = {"c": len(rows)}
            return

        if normalized.startswith(f"SELECT * FROM {svc.ORDER_TABLE} WHERE"):
            has_offset = "OFFSET %s" in normalized
            if has_offset:
                filter_params = params[:-2]
                limit, offset = int(params[-2]), int(params[-1])
            else:
                filter_params = params[:-1]
                limit, offset = int(params[-1]), 0
            rows = self._filter_orders(normalized, filter_params)
            rows.sort(key=lambda r: r["created_at"], reverse=True)
            self._many = [dict(r) for r in rows[offset : offset + limit]]
            return

        # Admin update order
        if normalized.startswith(f"UPDATE {svc.ORDER_TABLE} SET "):
            set_part = normalized.split(" SET ", 1)[1].split(" WHERE id=%s", 1)[0]
            cols = [seg.split("=", 1)[0].strip() for seg in set_part.split(",")]
            oid = str(params[-1])
            row = self.store["orders"].get(oid)
            if not row:
                self.rowcount = 0
                return
            for col, val in zip(cols, params[:-1]):
                row[col] = val
            self.rowcount = 1
            return

        raise AssertionError(f"Unhandled SQL in fake cursor: {normalized}")

    def _filter_orders(self, normalized: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
        where_clause = normalized.split(" WHERE ", 1)[1].split(" ORDER BY ", 1)[0]
        parts = [p.strip() for p in where_clause.split(" AND ")]
        rows = list(self.store["orders"].values())
        idx = 0
        for part in parts:
            if part == "1=1":
                continue
            col = part.split("=", 1)[0].strip()
            val = params[idx]
            idx += 1
            rows = [r for r in rows if r.get(col) == val]
        return rows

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
    store = {"addr_seq": 0, "addresses": {}, "orders": {}, "tasks": {}}
    return store, (lambda: _FakeConn(store))


class TestGuziOrderService(unittest.TestCase):
    def test_phone_and_product_type_normalization(self):
        self.assertEqual(svc.normalize_phone("+86 138 0013 8000"), "13800138000")
        self.assertEqual(svc.normalize_phone("010-88886666"), "010-88886666")
        with self.assertRaises(ValueError):
            svc.normalize_phone("12345")

        self.assertEqual(svc.normalize_product_type("badge"), "badge")
        self.assertEqual(svc.normalize_product_type("谷子"), "badge")
        self.assertEqual(svc.normalize_product_type("冰箱贴"), "fridge_magnet")
        self.assertEqual(svc.normalize_product_type("FRIDGE_MAGNET"), "fridge_magnet")
        with self.assertRaises(ValueError):
            svc.normalize_product_type("keychain")

    def test_image_url_allowlist(self):
        self.assertEqual(
            svc.validate_image_url("/api/miniprogram/moment-images/abc.jpg"),
            "/api/miniprogram/moment-images/abc.jpg",
        )
        self.assertEqual(
            svc.validate_image_url("https://chongxi.cloud/api/miniprogram/moment-images/a.png"),
            "https://chongxi.cloud/api/miniprogram/moment-images/a.png",
        )
        self.assertEqual(
            svc.validate_image_url("https://chongxi-bucket.oss-cn-beijing.aliyuncs.com/a.jpg"),
            "https://chongxi-bucket.oss-cn-beijing.aliyuncs.com/a.jpg",
        )
        with self.assertRaises(ValueError):
            svc.validate_image_url("http://chongxi.cloud/a.jpg")
        with self.assertRaises(ValueError):
            svc.validate_image_url("https://evil.example.com/a.jpg")

    def test_activity_address_save_read_and_update(self):
        store, factory = _make_store()
        empty = svc.get_activity_address("u_1", 1001, conn_factory=factory)
        self.assertTrue(empty["ok"])
        self.assertFalse(empty["exists"])
        self.assertIsNone(empty["address"])

        saved = svc.save_activity_address(
            "u_1",
            1001,
            {
                "store_type": "delivery",
                "store_name": "望京店",
                "province": "北京市",
                "city": "北京市",
                "district": "朝阳区",
                "detail_address": "望京SOHO T1 1201",
                "recipient_name": "张三",
                "phone": "13800138000",
            },
            conn_factory=factory,
        )
        self.assertTrue(saved["ok"])
        self.assertEqual(saved["address"]["activity_id"], 1001)
        self.assertEqual(saved["address"]["phone"], "13800138000")

        updated = svc.save_activity_address(
            "u_1",
            1001,
            {
                "store_type": "pickup",
                "store_name": "三里屯店",
                "province": "北京市",
                "city": "北京市",
                "district": "朝阳区",
                "detail_address": "太古里南区1层",
                "recipient_name": "李四",
                "phone": "13900139000",
            },
            conn_factory=factory,
        )
        self.assertEqual(updated["address"]["id"], saved["address"]["id"])
        self.assertEqual(updated["address"]["recipient_name"], "李四")
        self.assertEqual(len(store["addresses"]), 1)

        fetched = svc.get_activity_address("u_1", 1001, conn_factory=factory)
        self.assertTrue(fetched["exists"])
        self.assertEqual(fetched["address"]["store_name"], "三里屯店")

    def test_order_creation_inherits_activity_address_and_checks_task_owner(self):
        store, factory = _make_store()
        task_id = "a" * 32
        store["tasks"][task_id] = {
            "id": task_id,
            "user_id": "u_alice",
            "status": "succeeded",
            "image_url": "/api/miniprogram/moment-images/badge_1.jpg",
        }
        svc.save_activity_address(
            "u_alice",
            2001,
            {
                "province": "上海市",
                "city": "上海市",
                "district": "徐汇区",
                "detail_address": "漕河泾 88 号",
                "recipient_name": "爱丽丝",
                "phone": "13811112222",
            },
            conn_factory=factory,
        )

        # Wrong owner cannot reference Alice's image_task_id
        with self.assertRaises(PermissionError):
            svc.create_guzi_order(
                "u_bob",
                {
                    "product_type": "谷子",
                    "image_task_id": task_id,
                    "province": "上海市",
                    "city": "上海市",
                    "detail_address": "某路1号",
                    "recipient_name": "鲍勃",
                    "phone": "13822223333",
                },
                conn_factory=factory,
            )

        # Alice creates order inheriting saved address and task image_url
        res = svc.create_guzi_order(
            "u_alice",
            {
                "activity_id": 2001,
                "request_id": "req_alice_0001",
                "product_type": "冰箱贴",
                "image_task_id": task_id,
                "remark": "居中裁切",
            },
            conn_factory=factory,
        )
        self.assertTrue(res["ok"])
        self.assertTrue(res["created"])
        order = res["order"]
        self.assertEqual(order["product_type"], "fridge_magnet")
        self.assertEqual(order["product_type_label"], "冰箱贴")
        self.assertEqual(order["image_url"], "/api/miniprogram/moment-images/badge_1.jpg")
        self.assertEqual(order["recipient_name"], "爱丽丝")
        self.assertEqual(order["status"], "submitted")
        self.assertTrue(re.fullmatch(r"[a-f0-9]{32}", order["id"]))

        # Idempotent retry with same request_id
        retry = svc.create_guzi_order(
            "u_alice",
            {
                "activity_id": 2001,
                "request_id": "req_alice_0001",
                "product_type": "冰箱贴",
                "image_task_id": task_id,
            },
            conn_factory=factory,
        )
        self.assertFalse(retry["created"])
        self.assertEqual(retry["order"]["id"], order["id"])

        # User list & detail
        listed = svc.list_user_guzi_orders("u_alice", conn_factory=factory)
        self.assertEqual(len(listed["items"]), 1)
        detail = svc.get_user_guzi_order("u_alice", order["id"], conn_factory=factory)
        self.assertEqual(detail["order"]["id"], order["id"])
        with self.assertRaises(LookupError):
            svc.get_user_guzi_order("u_bob", order["id"], conn_factory=factory)

        # Admin list & fulfillment update
        admin_list = svc.list_admin_guzi_orders(product_type="fridge_magnet", conn_factory=factory)
        self.assertEqual(admin_list["total"], 1)
        updated = svc.update_admin_guzi_order(
            order["id"],
            {"status": "shipped", "tracking_no": "SF1234567890"},
            conn_factory=factory,
        )
        self.assertEqual(updated["order"]["status"], "shipped")
        self.assertEqual(updated["order"]["tracking_no"], "SF1234567890")

    def test_inline_address_syncs_back_to_activity_address(self):
        store, factory = _make_store()
        res = svc.create_guzi_order(
            "u_2",
            {
                "activity_id": 3001,
                "request_id": "req_sync_0001",
                "product_type": "badge",
                "image_url": "/api/miniprogram/moment-images/guzi.jpg",
                "address": {
                    "province": "浙江省",
                    "city": "杭州市",
                    "district": "西湖区",
                    "detail_address": "文三路100号",
                    "recipient_name": "王五",
                    "phone": "13700001111",
                },
            },
            conn_factory=factory,
        )
        self.assertTrue(res["created"])
        saved = svc.get_activity_address("u_2", 3001, conn_factory=factory)
        self.assertTrue(saved["exists"])
        self.assertEqual(saved["address"]["city"], "杭州市")
        self.assertEqual(saved["address"]["recipient_name"], "王五")


@unittest.skipUnless(HAS_APP_DEPS, "Flask/pymysql not installed in local python")
class TestGuziOrderRoutes(unittest.TestCase):
    def setUp(self):
        self.store, self.factory = _make_store()
        self.orig_connect = svc._connect
        self.orig_auth = mp_api.require_user_by_token
        self.orig_admin = mp_api._require_admin_token
        svc._connect = self.factory
        svc._schema_ready = False

        def fake_auth(token: str):
            if token == "tok_alice":
                return {"id": "u_alice"}
            raise PermissionError("请先登录")

        def fake_admin():
            from flask import request as flask_request

            if flask_request.headers.get("X-Admin-Token") != "secret-admin":
                raise PermissionError("无权限")

        mp_api.require_user_by_token = fake_auth
        mp_api._require_admin_token = fake_admin

        app = Flask(__name__)
        app.register_blueprint(mp_api.miniprogram_api)
        self.client = app.test_client()

    def tearDown(self):
        svc._connect = self.orig_connect
        mp_api.require_user_by_token = self.orig_auth
        mp_api._require_admin_token = self.orig_admin

    def test_routes_end_to_end(self):
        # Unauthenticated blocked with 401
        self.assertEqual(self.client.get("/api/miniprogram/activity/1001/address").status_code, 401)
        self.assertEqual(self.client.post("/api/miniprogram/guzi/orders", json={}).status_code, 401)

        headers = {"Authorization": "Bearer tok_alice"}
        r_save = self.client.put(
            "/api/miniprogram/activity/1001/address",
            headers=headers,
            json={
                "store_type": "delivery",
                "province": "北京市",
                "city": "北京市",
                "district": "海淀区",
                "detail_address": "中关村1号",
                "recipient_name": "白牙",
                "phone": "13800138000",
            },
        )
        self.assertEqual(r_save.status_code, 200)
        self.assertTrue(r_save.get_json()["ok"])

        r_get = self.client.get("/api/miniprogram/activity/1001/address", headers=headers)
        self.assertEqual(r_get.status_code, 200)
        self.assertTrue(r_get.get_json()["exists"])

        r_order = self.client.post(
            "/api/miniprogram/guzi/orders",
            headers=headers,
            json={
                "activity_id": 1001,
                "request_id": "order_route_0001",
                "product_type": "fridge_magnet",
                "image_url": "/api/miniprogram/moment-images/test.jpg",
            },
        )
        self.assertEqual(r_order.status_code, 201)
        oid = r_order.get_json()["order"]["id"]

        # Duplicate request_id returns 200
        r_dup = self.client.post(
            "/api/miniprogram/guzi/orders",
            headers=headers,
            json={
                "activity_id": 1001,
                "request_id": "order_route_0001",
                "product_type": "fridge_magnet",
                "image_url": "/api/miniprogram/moment-images/test.jpg",
            },
        )
        self.assertEqual(r_dup.status_code, 200)
        self.assertFalse(r_dup.get_json()["created"])

        # Admin routes
        self.assertEqual(self.client.get("/api/miniprogram/admin/guzi/orders").status_code, 401)
        r_admin = self.client.get(
            "/api/miniprogram/admin/guzi/orders",
            headers={"X-Admin-Token": "secret-admin"},
        )
        self.assertEqual(r_admin.status_code, 200)
        self.assertEqual(r_admin.get_json()["total"], 1)

        r_patch = self.client.patch(
            f"/api/miniprogram/admin/guzi/orders/{oid}",
            headers={"X-Admin-Token": "secret-admin"},
            json={"status": "producing"},
        )
        self.assertEqual(r_patch.status_code, 200)
        self.assertEqual(r_patch.get_json()["order"]["status"], "producing")


if __name__ == "__main__":
    unittest.main()
