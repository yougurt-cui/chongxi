"""Requirement 70: Activity address & physical guzi/fridge-magnet order storage service.

Provides:
  1. `miniprogram_activity_address`: per-(activity_id, user_id) saved address & store info
     (store_type, store_name, province, city, district, detail_address, recipient_name, phone).
  2. `miniprogram_guzi_order`: physical badge / fridge-magnet production orders linking
     image (image_task_id / image_url), product_type, recipient contact & address snapshot,
     with idempotency by (user_id, request_id) and admin fulfillment listing/updating.
"""
from __future__ import annotations

from datetime import datetime, timezone
import os
import re
import threading
from typing import Any, Callable
import uuid
from urllib.parse import urlparse

ADDRESS_TABLE = "miniprogram_activity_address"
ORDER_TABLE = "miniprogram_guzi_order"
IMAGE_GEN_TABLE = "miniprogram_image_generation"

PRODUCT_TYPE_ALIASES = {
    "badge": "badge",
    "guzi": "badge",
    "谷子": "badge",
    "徽章": "badge",
    "fridge_magnet": "fridge_magnet",
    "magnet": "fridge_magnet",
    "冰箱贴": "fridge_magnet",
}
PRODUCT_TYPE_LABELS = {
    "badge": "谷子徽章",
    "fridge_magnet": "冰箱贴",
}

ORDER_STATUSES = ("submitted", "producing", "shipped", "completed", "cancelled")

MOBILE_RE = re.compile(r"^1[3-9]\d{9}$")
LANDLINE_RE = re.compile(r"^0\d{2,3}-?\d{7,8}$")
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
TASK_ID_RE = re.compile(r"^[a-f0-9]{32}$")

_schema_lock = threading.Lock()
_schema_ready = False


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


def _clean_activity_id(value: Any, *, allow_zero: bool = False) -> int:
    if value in (None, "") and allow_zero:
        return 0
    try:
        parsed = int(str(value).strip())
    except (TypeError, ValueError) as exc:
        raise ValueError("activity_id 必须是整数") from exc
    if allow_zero:
        if parsed < 0:
            raise ValueError("activity_id 不能小于 0")
    else:
        if parsed <= 0:
            raise ValueError("activity_id 必须是正整数")
    return parsed


def _clean_user_id(value: Any) -> str:
    user_id = str(value if value is not None else "").strip()
    if not user_id or len(user_id) > 128:
        raise PermissionError("请先登录")
    return user_id


def normalize_product_type(value: Any) -> str:
    raw = str(value if value is not None else "").strip()
    mapped = PRODUCT_TYPE_ALIASES.get(raw.lower()) or PRODUCT_TYPE_ALIASES.get(raw)
    if not mapped:
        raise ValueError("product_type 仅支持 badge（谷子）或 fridge_magnet（冰箱贴）")
    return mapped


def normalize_phone(value: Any) -> str:
    raw = str(value if value is not None else "").strip()
    compact = re.sub(r"[\s]+", "", raw)
    if compact.startswith("+86"):
        compact = compact[3:]
    elif compact.startswith("86") and len(compact) == 13:
        compact = compact[2:]
    digits_only = compact.replace("-", "")
    if MOBILE_RE.fullmatch(digits_only):
        return digits_only
    if LANDLINE_RE.fullmatch(compact):
        return compact
    raise ValueError("请填写有效的联系电话（11位手机号或区号座机）")


def validate_image_url(value: Any) -> str:
    url = str(value if value is not None else "").strip()
    if not url:
        raise ValueError("请提供需要制作的图片地址或任务 ID")
    if len(url) > 2048:
        raise ValueError("图片地址长度不能超过 2048")
    if url.startswith("/api/miniprogram/"):
        return url
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.netloc:
        raise ValueError("图片地址必须为平台相对路径或合法的 HTTPS 链接")
    host = parsed.hostname or ""
    oss_base = os.getenv("ALIYUN_OSS_PUBLIC_BASE_URL", "").strip()
    oss_host = urlparse(oss_base).hostname if oss_base else ""
    allowed_hosts = {"chongxi.cloud", "www.chongxi.cloud"}
    if oss_host:
        allowed_hosts.add(oss_host)
    if host in allowed_hosts or host.endswith(".aliyuncs.com"):
        return url
    raise ValueError("图片地址必须来自宠析平台或已授权存储域名")


def validate_address_payload(payload: dict[str, Any]) -> dict[str, str]:
    if not isinstance(payload, dict):
        raise ValueError("地址参数格式不正确")
    store_type = _clean_text(payload.get("store_type") or "", 32)
    store_name = _clean_text(payload.get("store_name") or "", 128)
    province = _clean_text(payload.get("province") or "", 64)
    city = _clean_text(payload.get("city") or "", 64)
    district = _clean_text(payload.get("district") or "", 64)
    detail_address = _clean_text(
        payload.get("detail_address") or payload.get("address") or "", 255
    )
    recipient_name = _clean_text(
        payload.get("recipient_name") or payload.get("name") or "", 64
    )
    phone_raw = payload.get("phone") or payload.get("contact") or payload.get("mobile")

    if not province:
        raise ValueError("请填写省份（province）")
    if not city:
        raise ValueError("请填写城市（city）")
    if not detail_address:
        raise ValueError("请填写详细地址（detail_address）")
    if not recipient_name:
        raise ValueError("请填写联系人姓名（recipient_name）")
    phone = normalize_phone(phone_raw)

    return {
        "store_type": store_type,
        "store_name": store_name,
        "province": province,
        "city": city,
        "district": district,
        "detail_address": detail_address,
        "recipient_name": recipient_name,
        "phone": phone,
    }


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat(timespec="seconds")
    return str(value)


def _format_address(row: dict[str, Any] | None) -> dict[str, Any] | None:
    if not row:
        return None
    return {
        "id": row.get("id"),
        "activity_id": int(row["activity_id"]),
        "user_id": row["user_id"],
        "store_type": row.get("store_type") or "",
        "store_name": row.get("store_name") or "",
        "province": row.get("province") or "",
        "city": row.get("city") or "",
        "district": row.get("district") or "",
        "detail_address": row.get("detail_address") or "",
        "recipient_name": row.get("recipient_name") or "",
        "phone": row.get("phone") or "",
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def _format_order(row: dict[str, Any]) -> dict[str, Any]:
    ptype = row["product_type"]
    return {
        "id": row["id"],
        "user_id": row["user_id"],
        "activity_id": int(row.get("activity_id") or 0),
        "request_id": row["request_id"],
        "product_type": ptype,
        "product_type_label": PRODUCT_TYPE_LABELS.get(ptype, ptype),
        "image_task_id": row.get("image_task_id"),
        "image_url": row["image_url"],
        "store_type": row.get("store_type") or "",
        "store_name": row.get("store_name") or "",
        "province": row.get("province") or "",
        "city": row.get("city") or "",
        "district": row.get("district") or "",
        "detail_address": row.get("detail_address") or "",
        "recipient_name": row.get("recipient_name") or "",
        "phone": row.get("phone") or "",
        "remark": row.get("remark") or "",
        "status": row.get("status") or "submitted",
        "tracking_no": row.get("tracking_no"),
        "created_at": _iso(row.get("created_at")),
        "updated_at": _iso(row.get("updated_at")),
    }


def init_guzi_order_tables(*, conn_factory: Callable[[], Any] | None = None, force: bool = False) -> None:
    """Create Requirement 70 tables idempotently."""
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
                    CREATE TABLE IF NOT EXISTS {ADDRESS_TABLE} (
                        id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                        activity_id BIGINT UNSIGNED NOT NULL,
                        user_id VARCHAR(128) NOT NULL,
                        store_type VARCHAR(32) NOT NULL DEFAULT '',
                        store_name VARCHAR(128) NOT NULL DEFAULT '',
                        province VARCHAR(64) NOT NULL,
                        city VARCHAR(64) NOT NULL,
                        district VARCHAR(64) NOT NULL DEFAULT '',
                        detail_address VARCHAR(255) NOT NULL,
                        recipient_name VARCHAR(64) NOT NULL,
                        phone VARCHAR(32) NOT NULL,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        PRIMARY KEY (id),
                        UNIQUE KEY uq_mini_act_addr_user (activity_id, user_id),
                        KEY idx_mini_act_addr_user (user_id, updated_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
                cursor.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {ORDER_TABLE} (
                        id CHAR(32) NOT NULL,
                        user_id VARCHAR(128) NOT NULL,
                        activity_id BIGINT UNSIGNED NOT NULL DEFAULT 0,
                        request_id VARCHAR(64) NOT NULL,
                        product_type VARCHAR(32) NOT NULL,
                        image_task_id CHAR(32) NULL,
                        image_url VARCHAR(2048) NOT NULL,
                        store_type VARCHAR(32) NOT NULL DEFAULT '',
                        store_name VARCHAR(128) NOT NULL DEFAULT '',
                        province VARCHAR(64) NOT NULL,
                        city VARCHAR(64) NOT NULL,
                        district VARCHAR(64) NOT NULL DEFAULT '',
                        detail_address VARCHAR(255) NOT NULL,
                        recipient_name VARCHAR(64) NOT NULL,
                        phone VARCHAR(32) NOT NULL,
                        remark VARCHAR(255) NOT NULL DEFAULT '',
                        status VARCHAR(24) NOT NULL DEFAULT 'submitted',
                        tracking_no VARCHAR(64) NULL,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        PRIMARY KEY (id),
                        UNIQUE KEY uq_mini_guzi_order_req (user_id, request_id),
                        KEY idx_mini_guzi_order_user (user_id, created_at),
                        KEY idx_mini_guzi_order_activity (activity_id, created_at),
                        KEY idx_mini_guzi_order_status (status, created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
            conn.commit()
        if conn_factory is None:
            _schema_ready = True


def save_activity_address(
    user_id: str,
    activity_id: Any,
    payload: dict[str, Any],
    *,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    uid = _clean_user_id(user_id)
    aid = _clean_activity_id(activity_id, allow_zero=False)
    addr = validate_address_payload(payload)
    init_guzi_order_tables(conn_factory=conn_factory)
    now = _utc_now()
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO {ADDRESS_TABLE} (
                    activity_id, user_id, store_type, store_name,
                    province, city, district, detail_address,
                    recipient_name, phone, created_at, updated_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    store_type=VALUES(store_type),
                    store_name=VALUES(store_name),
                    province=VALUES(province),
                    city=VALUES(city),
                    district=VALUES(district),
                    detail_address=VALUES(detail_address),
                    recipient_name=VALUES(recipient_name),
                    phone=VALUES(phone),
                    updated_at=VALUES(updated_at)
                """,
                (
                    aid,
                    uid,
                    addr["store_type"],
                    addr["store_name"],
                    addr["province"],
                    addr["city"],
                    addr["district"],
                    addr["detail_address"],
                    addr["recipient_name"],
                    addr["phone"],
                    now,
                    now,
                ),
            )
            cursor.execute(
                f"SELECT * FROM {ADDRESS_TABLE} WHERE activity_id=%s AND user_id=%s LIMIT 1",
                (aid, uid),
            )
            saved = cursor.fetchone()
        conn.commit()
    return {"ok": True, "address": _format_address(saved)}


def get_activity_address(
    user_id: str,
    activity_id: Any,
    *,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    uid = _clean_user_id(user_id)
    aid = _clean_activity_id(activity_id, allow_zero=False)
    init_guzi_order_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT * FROM {ADDRESS_TABLE} WHERE activity_id=%s AND user_id=%s LIMIT 1",
                (aid, uid),
            )
            row = cursor.fetchone()
    formatted = _format_address(row)
    return {"ok": True, "exists": formatted is not None, "address": formatted}


def create_guzi_order(
    user_id: str,
    payload: dict[str, Any],
    *,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Create a physical guzi / fridge-magnet order (idempotent by request_id)."""
    uid = _clean_user_id(user_id)
    if not isinstance(payload, dict):
        raise ValueError("请求体必须为 JSON 对象")

    aid = _clean_activity_id(payload.get("activity_id"), allow_zero=True)
    product_type = normalize_product_type(payload.get("product_type"))
    remark = _clean_text(payload.get("remark") or "", 255)

    raw_req_id = str(payload.get("request_id") or "").strip()
    if raw_req_id:
        if not REQUEST_ID_RE.fullmatch(raw_req_id):
            raise ValueError("request_id 需为 8-64 位字母、数字、下划线或短横线")
        request_id = raw_req_id
    else:
        request_id = f"guzi_order_{uuid.uuid4().hex[:20]}"

    raw_task_id = str(payload.get("image_task_id") or "").strip()
    if raw_task_id and not TASK_ID_RE.fullmatch(raw_task_id):
        raise ValueError("image_task_id 格式不正确")
    image_task_id = raw_task_id or None

    raw_image_url = str(payload.get("image_url") or "").strip()
    if raw_image_url:
        image_url = validate_image_url(raw_image_url)
    elif not image_task_id:
        raise ValueError("image_url 与 image_task_id 至少需要提供一个")
    else:
        image_url = ""

    # Address can be passed directly (top-level or nested under `address`), or inherited from activity address
    addr_source = payload.get("address") if isinstance(payload.get("address"), dict) else payload
    has_inline_addr = any(
        str(addr_source.get(k) or "").strip()
        for k in ("province", "city", "detail_address", "address", "recipient_name", "name", "phone", "mobile", "contact")
    )
    addr = validate_address_payload(addr_source) if has_inline_addr else None

    init_guzi_order_tables(conn_factory=conn_factory)
    now = _utc_now()
    connect = conn_factory or _connect

    with connect() as conn:
        with conn.cursor() as cursor:
            # 1. Idempotency check
            if raw_req_id:
                cursor.execute(
                    f"SELECT * FROM {ORDER_TABLE} WHERE user_id=%s AND request_id=%s LIMIT 1",
                    (uid, request_id),
                )
                existing = cursor.fetchone()
                if existing:
                    return {"ok": True, "created": False, "order": _format_order(existing)}

            # 2. Resolve/verify image_task_id ownership if provided
            if image_task_id:
                cursor.execute(
                    f"SELECT id, user_id, status, image_url FROM {IMAGE_GEN_TABLE} WHERE id=%s LIMIT 1",
                    (image_task_id,),
                )
                task_row = cursor.fetchone()
                if not task_row or task_row.get("user_id") != uid:
                    raise PermissionError("图片任务不存在或不属于当前用户")
                if not image_url:
                    task_url = str(task_row.get("image_url") or "").strip()
                    if not task_url:
                        raise ValueError("该生图任务尚未生成可用图片，请稍后重试或直接传入 image_url")
                    image_url = validate_image_url(task_url)

            # 3. Fallback to saved activity address if inline address omitted
            if addr is None:
                if aid <= 0:
                    raise ValueError("请填写寄送地址与联系方式")
                cursor.execute(
                    f"SELECT * FROM {ADDRESS_TABLE} WHERE activity_id=%s AND user_id=%s LIMIT 1",
                    (aid, uid),
                )
                saved_addr = cursor.fetchone()
                if not saved_addr:
                    raise ValueError("请填写寄送地址与联系方式")
                addr = {
                    "store_type": saved_addr.get("store_type") or "",
                    "store_name": saved_addr.get("store_name") or "",
                    "province": saved_addr["province"],
                    "city": saved_addr["city"],
                    "district": saved_addr.get("district") or "",
                    "detail_address": saved_addr["detail_address"],
                    "recipient_name": saved_addr["recipient_name"],
                    "phone": saved_addr["phone"],
                }
            elif aid > 0:
                # Sync address back to activity address table for convenient prefill next time
                cursor.execute(
                    f"""
                    INSERT INTO {ADDRESS_TABLE} (
                        activity_id, user_id, store_type, store_name,
                        province, city, district, detail_address,
                        recipient_name, phone, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        store_type=VALUES(store_type),
                        store_name=VALUES(store_name),
                        province=VALUES(province),
                        city=VALUES(city),
                        district=VALUES(district),
                        detail_address=VALUES(detail_address),
                        recipient_name=VALUES(recipient_name),
                        phone=VALUES(phone),
                        updated_at=VALUES(updated_at)
                    """,
                    (
                        aid,
                        uid,
                        addr["store_type"],
                        addr["store_name"],
                        addr["province"],
                        addr["city"],
                        addr["district"],
                        addr["detail_address"],
                        addr["recipient_name"],
                        addr["phone"],
                        now,
                        now,
                    ),
                )

            order_id = uuid.uuid4().hex
            cursor.execute(
                f"""
                INSERT INTO {ORDER_TABLE} (
                    id, user_id, activity_id, request_id, product_type,
                    image_task_id, image_url,
                    store_type, store_name, province, city, district, detail_address,
                    recipient_name, phone, remark, status, tracking_no,
                    created_at, updated_at
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, 'submitted', NULL,
                    %s, %s
                )
                """,
                (
                    order_id,
                    uid,
                    aid,
                    request_id,
                    product_type,
                    image_task_id,
                    image_url,
                    addr["store_type"],
                    addr["store_name"],
                    addr["province"],
                    addr["city"],
                    addr["district"],
                    addr["detail_address"],
                    addr["recipient_name"],
                    addr["phone"],
                    remark,
                    now,
                    now,
                ),
            )
            cursor.execute(f"SELECT * FROM {ORDER_TABLE} WHERE id=%s LIMIT 1", (order_id,))
            created = cursor.fetchone()
        conn.commit()
    return {"ok": True, "created": True, "order": _format_order(created)}


def list_user_guzi_orders(
    user_id: str,
    *,
    status: str | None = None,
    limit: int = 20,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    uid = _clean_user_id(user_id)
    limit = max(1, min(100, int(limit)))
    clauses = ["user_id=%s"]
    params: list[Any] = [uid]
    if status:
        st = str(status).strip()
        if st not in ORDER_STATUSES:
            raise ValueError(f"不支持的订单状态: {st}")
        clauses.append("status=%s")
        params.append(st)
    init_guzi_order_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT * FROM {ORDER_TABLE} WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT %s",
                (*params, limit),
            )
            rows = cursor.fetchall()
    return {"ok": True, "items": [_format_order(r) for r in rows]}


def get_user_guzi_order(
    user_id: str,
    order_id: str,
    *,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    uid = _clean_user_id(user_id)
    oid = str(order_id or "").strip()
    if not TASK_ID_RE.fullmatch(oid):
        raise LookupError("制作订单不存在")
    init_guzi_order_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT * FROM {ORDER_TABLE} WHERE id=%s AND user_id=%s LIMIT 1",
                (oid, uid),
            )
            row = cursor.fetchone()
    if not row:
        raise LookupError("制作订单不存在")
    return {"ok": True, "order": _format_order(row)}


def list_admin_guzi_orders(
    *,
    status: str | None = None,
    product_type: str | None = None,
    activity_id: Any = None,
    limit: int = 50,
    offset: int = 0,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    limit = max(1, min(200, int(limit)))
    offset = max(0, int(offset))
    clauses = ["1=1"]
    params: list[Any] = []
    if status:
        st = str(status).strip()
        if st not in ORDER_STATUSES:
            raise ValueError(f"不支持的订单状态: {st}")
        clauses.append("status=%s")
        params.append(st)
    if product_type:
        clauses.append("product_type=%s")
        params.append(normalize_product_type(product_type))
    if activity_id not in (None, ""):
        clauses.append("activity_id=%s")
        params.append(_clean_activity_id(activity_id, allow_zero=True))
    init_guzi_order_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(
                f"SELECT COUNT(*) AS c FROM {ORDER_TABLE} WHERE {' AND '.join(clauses)}",
                tuple(params),
            )
            total = int((cursor.fetchone() or {}).get("c") or 0)
            cursor.execute(
                f"SELECT * FROM {ORDER_TABLE} WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT %s OFFSET %s",
                (*params, limit, offset),
            )
            rows = cursor.fetchall()
    return {
        "ok": True,
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [_format_order(r) for r in rows],
    }


def update_admin_guzi_order(
    order_id: str,
    payload: dict[str, Any],
    *,
    conn_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    oid = str(order_id or "").strip()
    if not TASK_ID_RE.fullmatch(oid):
        raise LookupError("制作订单不存在")
    if not isinstance(payload, dict):
        raise ValueError("请求体必须为 JSON 对象")

    sets: list[str] = []
    params: list[Any] = []
    if "status" in payload and payload["status"] is not None:
        st = str(payload["status"]).strip()
        if st not in ORDER_STATUSES:
            raise ValueError(f"status 仅支持: {', '.join(ORDER_STATUSES)}")
        sets.append("status=%s")
        params.append(st)
    if "tracking_no" in payload:
        tno = _clean_text(payload.get("tracking_no") or "", 64)
        sets.append("tracking_no=%s")
        params.append(tno or None)
    if "remark" in payload:
        sets.append("remark=%s")
        params.append(_clean_text(payload.get("remark") or "", 255))
    if not sets:
        raise ValueError("至少提供一个可更新字段（status / tracking_no / remark）")

    sets.append("updated_at=%s")
    params.append(_utc_now())
    params.append(oid)

    init_guzi_order_tables(conn_factory=conn_factory)
    connect = conn_factory or _connect
    with connect() as conn:
        with conn.cursor() as cursor:
            cursor.execute(f"UPDATE {ORDER_TABLE} SET {', '.join(sets)} WHERE id=%s", tuple(params))
            if cursor.rowcount == 0:
                raise LookupError("制作订单不存在")
            cursor.execute(f"SELECT * FROM {ORDER_TABLE} WHERE id=%s LIMIT 1", (oid,))
            updated = cursor.fetchone()
        conn.commit()
    return {"ok": True, "order": _format_order(updated)}
