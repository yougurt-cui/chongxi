from unittest.mock import patch

import pytest
from flask import Flask

from api.douyin_workbench_api import bp


@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("DY_OPERATOR","product")
    monkeypatch.setenv("DY_OPERATOR_DESKTOP","vnc://127.0.0.1:15967")
    app = Flask(__name__)
    app.secret_key = "workbench-test-only"
    app.register_blueprint(bp)
    return app.test_client()


def sign_in(client, username="product", role="member"):
    with client.session_transaction() as session:
        session["workbench_user"] = {"username":username,"role":role}


def test_account_and_origin_are_checked_before_opening_desktop(client):
    route = "/douyin-collection/login"
    headers = {"X-Workbench-Action":"douyin"}
    assert client.post(route,json={},headers=headers).status_code == 401
    sign_in(client,"someone-else")
    assert client.post(route,json={},headers=headers).status_code == 403
    sign_in(client,"product","brand_growth")
    assert client.post(route,json={},headers=headers).status_code == 403
    sign_in(client)
    assert client.post(route,json={}).status_code == 403
    assert client.post(route,json={},headers={**headers,"Origin":"https://third-party.test"}).status_code == 403
    with patch("services.douyin_workbench.request_login") as login:
        response = client.post(route,json={},headers=headers)
        assert response.json == {"desktop":"vnc://127.0.0.1:15967"}
        assert "no-store" in response.headers["Cache-Control"]
        login.assert_called_once()


def test_login_target_cannot_be_supplied_by_client(client,monkeypatch):
    sign_in(client)
    monkeypatch.delenv("DY_OPERATOR_DESKTOP")
    response=client.post("/douyin-collection/login",json={"desktop":"https://other.test"},
                         headers={"X-Workbench-Action":"douyin"})
    assert response.status_code==409


def test_start_needs_idempotency_token(client):
    sign_in(client)
    assert client.post("/douyin-collection/batch",json={"count":3},
                       headers={"X-Workbench-Action":"douyin"}).status_code == 400


def test_mysql_batch_checkpoint_resume_and_duplicate_start(client,monkeypatch):
    """Optional integration check; the caller provisions a fresh disposable MySQL schema."""
    import os
    import uuid
    import threading
    from services import douyin_workbench as ops
    from services import douyin_incremental as inc
    from scripts import douyin_workbench_worker as worker

    if not os.getenv("MODEL_KNOWLEDGE_DATABASE","").startswith("dy66_wb_ci_"):
        pytest.skip("requires an isolated dy66_wb_ci_ MySQL schema")
    with ops.transaction() as c:
        c.execute("SHOW TABLES")
        assert not c.fetchall(), "use a fresh test schema"
        c.execute("""CREATE TABLE experience_search_term(search_term VARCHAR(255),knowledge_type VARCHAR(32))""")
        c.executemany("INSERT INTO experience_search_term VALUES(%s,'问题类')",[("词甲",),("词乙",),("词丙",)])
    ops.install()
    with ops.transaction() as c:
        c.execute(f"UPDATE {ops.CONTROL} SET heartbeat=UTC_TIMESTAMP(),account='ready'")
    sign_in(client)
    headers = {"X-Workbench-Action":"douyin"}
    def start():
        return client.post("/douyin-collection/batch",json={"count":3,"request_id":uuid.uuid4().hex},headers=headers).json["id"]
    bid = start()
    assert start() == bid
    observed = []
    lock = threading.Lock()
    fail_once = [True]
    def fixture(action, **args):
        if action == "search":
            observed.append(("search",args["term"]))
            return "aweme_id,title,desc,source_keyword\n"+ "".join(f"{aid},测试帖,内容,{args['term']}\n" for aid in ("11","12"))
        aid = args["source"]["aweme_id"]
        with lock:
            observed.append(("post",aid))
            if aid == "12" and fail_once:
                fail_once.pop()
                raise ValueError("test interruption")
        return {"id":aid,"title":"测试帖","published":"","comments":[{"id":"100","text":"样本"}],
                "native_comments":f"aweme_id,评论,检索词\n{aid},样本,{args['source']['source_keyword']}\n"}
    monkeypatch.setattr(worker,"browser",fixture)
    worker.process(bid)
    with pytest.raises(ValueError,match="interruption"):
        worker.process(bid)
    worker.pause(bid,"测试暂停")
    assert ops.status()["batch"]["items"][0]["saved"] == 1
    assert client.post(f"/douyin-collection/batch/{bid}/resume",json={},headers=headers).status_code == 200
    for _ in range(12):
        worker.process(bid)
        if ops.status()["batch"]["state"] == "complete":
            break
    batch=ops.status()["batch"]
    assert batch["state"]=="complete" and all(i["done"] for i in batch["items"])
    assert sum(i["comments"] for i in batch["items"])==2
    assert len([i for i in observed if i[0]=="search"])==3
    assert observed.count(("post","11"))==1
    assert observed.count(("post","12"))==2
    with ops.transaction() as c:
        c.execute(f"SELECT COUNT(*) n FROM {inc.RUN}")
        assert c.fetchone()["n"]==3
    result=client.get(f"/douyin-collection/batch/{bid}/csv")
    import io,zipfile
    with zipfile.ZipFile(io.BytesIO(result.data)) as archive:
        assert len(archive.namelist())==6
