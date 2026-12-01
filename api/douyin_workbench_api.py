import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from flask import Blueprint, jsonify, request, send_from_directory, session
from pymysql import MySQLError

from services import douyin_workbench as ops

bp = Blueprint("douyin_workbench", __name__, url_prefix="/douyin-collection")


@bp.before_request
def authorize():
    user = session.get("workbench_user") or {}
    if not user:
        return jsonify(error="请先登录宠析工作台"), 401
    if user.get("role") not in ("data_admin", "member") or user.get("username") != os.getenv("DY_OPERATOR", "") or not user.get("username"):
        return jsonify(error="当前账号没有抖音采集操作权限"), 403
    if request.method == "POST":
        origin = request.headers.get("Origin")
        if not request.is_json or request.headers.get("X-Workbench-Action") != "douyin" or (
            origin and urlsplit(origin).netloc != request.host
        ):
            return jsonify(error="请从本工作台页面操作"), 403


@bp.after_request
def private_response(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    return response


@bp.errorhandler(ValueError)
def invalid(error):
    return jsonify(error=str(error)), 409


@bp.errorhandler(MySQLError)
def database_error(error):
    return jsonify(error="采集服务暂不可用，请检查服务器连接和初始化状态"), 503


@bp.get("/")
def page():
    return send_from_directory(Path(__file__).resolve().parents[1] / "web", "douyin-collection.html")


@bp.get("/status")
def status():
    return jsonify(**ops.status(), limit=int(os.getenv("DY_BATCH_LIMIT", "20")))


@bp.post("/login")
def login():
    # This URL opens the operator's provisioned remote desktop, never a QR relay.
    desktop = os.getenv("DY_OPERATOR_DESKTOP", "")
    if not (desktop.startswith("https://") or re.fullmatch(r"vnc://127\.0\.0\.1:\d{1,5}", desktop)):
        raise ValueError("管理员尚未配置操作员的远程登录窗口")
    ops.request_login()
    return jsonify(desktop=desktop)


@bp.post("/batch")
def start():
    data = request.get_json()
    if not isinstance(data, dict) or not re.fullmatch("[a-f0-9]{32}", str(data.get("request_id", ""))):
        return jsonify(error="无效的批次请求"), 400
    bid = ops.start(data.get("count"), data["request_id"], session["workbench_user"]["username"])
    return jsonify(id=bid)


@bp.post("/batch/<bid>/<action>")
def change_state(bid, action):
    if action not in ("pause", "resume"):
        return jsonify(error="未知操作"), 404
    ops.change_state(bid, action)
    return jsonify(ok=True)


@bp.get("/batch/<bid>/csv")
def export(bid):
    import io
    import zipfile
    from flask import send_file
    from services import douyin_incremental as inc
    with ops.transaction() as c:
        c.execute(f"""SELECT i.task_id,r.contents_csv,r.comments_csv FROM {ops.ITEM} i
                    JOIN {inc.RUN} r ON i.run_id=r.run_id WHERE i.batch_id=%s ORDER BY i.task_id""", bid)
        rows = c.fetchall()
    if not rows:
        return jsonify(error="本批暂时没有已入库的结果"), 404
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for row in rows:
            for name in ("contents", "comments"):
                archive.writestr(f"{row['task_id']}/{name}.csv", row[name+"_csv"])
    output.seek(0)
    return send_file(output,as_attachment=True,download_name=f"douyin-{bid}.zip",mimetype="application/zip")
