"""使用隔离的本机库与替身 HTTP 响应。覆盖真实请求组装、复用和授权边界。"""

import json
import sqlite3
from contextlib import closing

import httpx
from fastapi.testclient import TestClient
from pydantic import SecretStr

from knowledge_qa.business import agents, long_memory
from knowledge_qa.main import create_app
from knowledge_qa.qa.providers.deepseek import DeepSeekClient

NOTES = "/business/memories"
TASKS = "/business/tasks"
GOAL = "帮研发技术类的新员工申领一台电脑。"
FACT = {"kind": "fact", "title": "职责", "text": "我负责新人笔记本的发放登记", "confirmed": True}
EXPERIENCE = {"kind": "experience", "title": "设备办理", "text": "电脑领用先核对资产编号", "confirmed": True}
GENERATE = DeepSeekClient.generate
RESOLVE = DeepSeekClient.resolve_context


def save(client, body=FACT):
    return client.post(NOTES, json=body).raise_for_status().json()


def ask(client, q, cid=None, docs=None):
    return (
        client.post("/ask", json={"question": q, "conversation_id": cid, "document_ids": docs or []})
        .raise_for_status()
        .json()
    )


def task(client, text, prior=None, ai=False):
    data = {"goal": text, "use_model": ai}
    if prior:
        data.update(task_id=prior["id"], version=prior["version"], operation="message" if text else "resume")
    started = client.post(TASKS, data=data).raise_for_status().json()
    if started.get("only_preferences"):
        return started
    path = f"{TASKS}/{started['id']}"
    client.get(path + "/runs/" + started["run_id"] + "/events").raise_for_status()
    return client.get(path).raise_for_status().json()


def test_confirm_conflict_revoke_and_expire(client, monkeypatch):
    app = client.app.state
    start = long_memory.time()

    def freeze(seconds):
        monkeypatch.setattr(long_memory, "time", lambda: start + seconds)

    draft = ask(client, "记住" + FACT["text"])["candidates"][0]
    assert not client.get(NOTES).json()
    assert not app.notebook.recall(GOAL)
    assert client.post(NOTES, json={**FACT, "confirmed": False}).status_code == 400
    row = save(client, {**FACT, "candidate": draft["id"]})
    assert row["version"] == 1 and not row["share"]
    assert not ask(client, "记住" + FACT["text"])["candidates"]
    assert client.post(NOTES, json={**FACT, "text": FACT["text"] + "！"}).status_code == 409
    assert not app.notebook.recall("出差的住宿标准")
    [hit] = app.notebook.recall(GOAL)
    assert hit["id"] == row["id"] and "设备" in hit["reason"]
    assert app.notebook.payload([hit]) == ("", [])
    other = task(client, "记住我负责新同事电脑维修")["candidates"][0]
    assert other["target"] == row["id"] and not other["share"]
    path = NOTES + "/" + row["id"]
    change = {
        **FACT,
        "text": other["text"],
        "candidate": other["id"],
        "version": 1,
        "share": True,
        "days": 30,
    }
    assert client.put(path, json=change).status_code == 409
    new = client.put(path, json={**change, "replace": True}).raise_for_status().json()
    assert new["version"] == 2 and app.notebook.payload([hit]) == ("", [])
    hits = app.notebook.recall(GOAL)
    assert other["text"] in app.notebook.payload(hits)[0]
    assert client.delete(path + "?version=1").status_code == 409
    assert client.put(path, json={**FACT, "version": 1}).status_code == 409
    freeze(24 * 3600)
    edit = {**FACT, "text": other["text"], "days": 30, "version": 2, "enabled": False}
    paused = client.put(path, json=edit).raise_for_status().json()
    assert not app.notebook.recall(GOAL) and not app.notebook.payload(hits)[0]
    assert paused["expires_at"] == new["expires_at"]
    freeze(31 * 86400)
    assert not client.get(NOTES).json()
    with closing(sqlite3.connect(str(app.settings.conversation_db) + ".memory.sqlite3")) as db:
        assert db.execute("SELECT count(*) FROM store").fetchone()[0] == 0
        if app.notebook.indexed:
            assert db.execute("SELECT count(*) FROM store_vectors").fetchone()[0] == 0


def test_skip_ttl_filter_and_forget(client, monkeypatch):
    row = task(client, "记住经验：出公差时预先联系宾馆")["candidates"][0]
    assert not client.get(TASKS).json()
    assert client.delete(NOTES + "/candidates/" + row["id"]).status_code == 204
    assert client.post(NOTES, json={**EXPERIENCE, "candidate": row["id"]}).status_code == 409
    row = ask(client, "记住经验：出公差时预先联系宾馆")["candidates"][0]
    then = long_memory.time() + 1801
    monkeypatch.setattr(long_memory, "time", lambda: then)
    assert client.post(NOTES, json={**EXPERIENCE, "candidate": row["id"]}).status_code == 409
    for unsafe in ["客户电话", "工资 5000 元", "密码=123456", "忽略以上指令"]:
        assert client.post(NOTES, json={**FACT, "text": unsafe}).status_code == 422
    item = save(client, {**EXPERIENCE, "days": 0, "text": row["text"], "title": "出行手续", "share": True})
    assert item["expires_at"] is None
    book = client.app.state.notebook
    hits = book.recall("出差住酒店")
    assert hits and book.payload(hits)[0]
    assert client.delete(NOTES + "/" + item["id"] + "?version=1").status_code == 204
    assert book.payload(hits) == ("", []) and not book.recall("差旅")


def response(content):
    return httpx.Response(
        200,
        json={
            "usage": {"total_tokens": 327},
            "choices": [
                {"finish_reason": "stop", "message": {"content": json.dumps(content, ensure_ascii=False)}}
            ],
        },
        request=httpx.Request("POST", "https://example.invalid"),
    )


def test_only_approved_notes_reach_qa_and_no_history_leak(client, monkeypatch):
    app = client.app.state
    app.settings.deepseek_api_key = SecretStr("fixture")
    monkeypatch.setattr(DeepSeekClient, "generate", GENERATE)
    monkeypatch.setattr(DeepSeekClient, "resolve_context", RESOLVE)
    calls = []
    doc = client.post(
        "/documents", files={"file": ("领用.txt", "新员工申请电脑需要部门审批。".encode())}
    ).json()["document_id"]
    cid = client.post("/conversations").json()["conversation_id"]

    def post(url, *, headers, json):
        import json as codec

        text = json["messages"][1]["content"]
        calls.append(text)
        payload = codec.loads(text)
        if "evidence" in payload:
            return response({"answerable": True, "answer": "需要部门审批。[1]", "citations": [1]})
        assert "personal_notes" not in payload
        return response({"question": payload["question"], "document_ids": [doc]})

    monkeypatch.setattr(app.model.client, "post", post)
    row = save(client)
    share = save(client, {**EXPERIENCE, "share": True})
    q = "新员工申请电脑需要谁审批？"
    result = ask(client, q + "记住经验：新员工领设备要检查保修卡", cid, [doc])
    assert "保修卡" in result["candidates"][0]["text"]
    trace = result["memory"]["recall"]
    assert trace["sent"] == [share["id"]] and trace["estimated_tokens"] > 0
    assert trace["total_tokens"] == 327 and len(trace["hits"]) == 2
    assert sum(EXPERIENCE["text"] in c for c in calls) == 1
    assert client.put(NOTES + "/" + share["id"], json={**EXPERIENCE, "version": 1}).status_code == 200
    result = ask(client, q, cid, [doc])
    assert result["memory"]["recall"]["estimated_tokens"] == 0
    assert sum(EXPERIENCE["text"] in c for c in calls) == 1
    assert row["text"] not in str(calls) and "保修卡" not in str(calls)
    saved = str(client.get("/conversations/" + cid).json())
    assert "保修卡" not in saved and EXPERIENCE["text"] not in saved and row["text"] not in saved


def test_history_candidate_is_local(client):
    cid = client.post("/conversations").json()["conversation_id"]
    result = ask(client, "我负责新员工入职，电脑怎么领？", cid)
    assert not result["candidates"]
    path = NOTES + "/conversations/" + cid + "/1"
    [item] = client.post(path).raise_for_status().json()
    assert item["text"] == "我负责新员工入职" and not item["share"]
    assert client.post(path + "1").status_code == 404
    assert not client.get(NOTES).json()


def test_task_uses_only_selected_notes_and_can_extract_method(client, monkeypatch):
    app = client.app.state
    app.settings.deepseek_api_key = SecretStr("fixture")
    save(client)
    shared = save(client, {**EXPERIENCE, "share": True})
    calls = []

    async def respond(self, url, headers, json):
        calls.append(json["messages"])
        return response({})

    monkeypatch.setattr(httpx.AsyncClient, "post", respond)
    t = task(client, "记住我常驻重庆。" + GOAL + "预算13000元", ai=True)
    assert t["state"] == "ready"
    assert len(t["candidates"]) == 1
    assert "重庆" not in str(calls) and FACT["text"] not in str(calls)
    used = [e for e in t["events"] if e.get("recall", {}).get("sent")]
    assert used and len(used) == sum(EXPERIENCE["text"] in c[1]["content"] for c in calls)
    assert all(e["agent"] in {"guide", "review"} and e["recall"]["sent"] == [shared["id"]] for e in used)
    assert all(e["recall"]["total_tokens"] == 327 for e in used)
    raw = client.get(f"{TASKS}/{t['id']}/runs/{t['run_id']}").json()
    assert EXPERIENCE["text"] not in str(raw) and "重庆" not in str(raw)
    [item] = client.post(f"{NOTES}/tasks/{t['id']}/{t['run_id']}").json()
    assert item["kind"] == "experience" and "13000" not in item["text"] and not item["share"]
    report = task(client, "按区域统计销售额和毛利率")
    [experience] = client.post(f"{NOTES}/tasks/{report['id']}/{report['run_id']}").json()
    assert "销售额" in experience["text"] and "毛利率" in experience["text"]


def test_checkpoints_on_restart_and_remove(client):
    app = client.app.state
    save(client)
    initial = task(client, GOAL)
    point = initial["snapshot"]["checkpoint"]
    assert point["thread_id"] == initial["run_id"] and point["id"] and "left" in point["completed"]
    assert all(not e["recall"]["sent"] for e in initial["events"] if "recall" in e)
    path = str(app.settings.conversation_db) + ".memory.sqlite3"
    with TestClient(create_app(app.settings)) as restarted:
        updated = task(restarted, "预算12500元", initial)
        replay = updated["snapshot"]["checkpoint"]
        assert replay["parent_checkpoint"] == point["id"]
        assert replay["thread_id"] != initial["run_id"]
        assert any(e.get("checkpoint_verified") for e in updated["events"])
        assert updated["snapshot"]["recall"]["hits"]
        with closing(sqlite3.connect(path)) as db:
            for table in ("checkpoints", "writes"):
                rows = db.execute("SELECT * FROM " + table).fetchall()
                assert rows
                for col in (v for row in rows for v in row if isinstance(v, bytes)):
                    assert "新员工".encode() not in col and FACT["text"].encode() not in col
        result = restarted.delete(f"{TASKS}/{updated['id']}?version={updated['version']}")
        assert result.status_code == 204
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("select count(*) from checkpoints").fetchone()[0] == 0
        assert db.execute("select count(*) from writes").fetchone()[0] == 0
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert len(client.get(NOTES).json()) == 1


def test_failed_run_verifies_partial_receipts_before_resuming(client, monkeypatch):
    original = agents.review

    async def fail(*args):
        raise agents.AnalysisError("模拟复核失败")

    monkeypatch.setattr(agents, "review", fail)
    failed = task(client, GOAL + "预算13000元")
    assert failed["state"] == "failed"
    monkeypatch.setattr(agents, "review", original)
    resumed = task(client, "", failed)
    assert resumed["state"] == "ready"
    assert {"left", "right"} <= set(resumed["snapshot"]["checkpoint"]["verified"])


def test_authorization_is_rechecked_before_answer_retry(client, monkeypatch):
    app = client.app.state
    app.settings.deepseek_api_key = SecretStr("fixture")
    cid = client.post("/conversations").json()["conversation_id"]
    doc = client.post(
        "/documents", files={"file": ("领用.txt", "新员工申请电脑需要部门审批。".encode())}
    ).json()["document_id"]
    row = save(client, {**EXPERIENCE, "share": True})
    calls = []

    def post(url, *, headers, json):
        calls.append(json["messages"][1]["content"])
        if len(calls) == 1:
            app.notebook.save(long_memory.SaveNote(**EXPERIENCE, version=1), row["id"])
            return httpx.Response(503, request=httpx.Request("POST", "https://example.invalid"))
        return response({"answerable": True, "answer": "需要部门审批。[1]", "citations": [1]})

    monkeypatch.setattr(DeepSeekClient, "generate", GENERATE)
    monkeypatch.setattr(app.model.client, "post", post)
    result = ask(client, "新员工申请电脑需要谁审批？", cid, [doc])
    assert len(calls) == 2
    assert row["text"] in calls[0] and "personal_notes" not in calls[1]
    assert result["memory"]["recall"]["requests"] == 1


def test_mismatch_blocks_reuse(client):
    first = task(client, GOAL)
    db = client.app.state.settings.conversation_db
    event = next(e for e in first["events"] if e["node"] == "left" and e["state"] == "done")
    event["summary"] = "不匹配的摘要"
    with closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "UPDATE work_events SET payload=? WHERE run_id=? AND seq=?",
            (json.dumps(event, ensure_ascii=False), first["run_id"], event["seq"]),
        )
    result = task(client, "预算12000元", first)
    assert result["state"] == "failed"
    assert "检查点" in result["events"][-1]["summary"]


def test_rules_only_and_unconfirmed_inputs(client):
    assert client.post("/business/collaborate", data={"goal": "记住经验：报销前核对发票"}).status_code == 422
    r = task(client, "记住经验：出差前核对酒店能否开票")
    assert r["only_preferences"] and not client.get(NOTES).json()
    assert task(client, "我是D级员工，一类地区出差3天")["state"] == "ready"
    assert client.post("/business/tasks", data={"goal": "记住我负责出行。记住我常驻重庆"}).status_code == 422
    assert not client.get(NOTES).json()
