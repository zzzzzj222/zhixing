"""对话话题、数据指纹、审单与工单的隔离恢复。"""

import json
from contextlib import closing
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from knowledge_qa.business.audit.documents import SAMPLE
from knowledge_qa.business.preferences import preference_request
from knowledge_qa.main import create_app
from knowledge_qa.qa.providers.deepseek import DeepSeekClient
from knowledge_qa.schemas.conversation import ResolvedContext


def mock_qa(client, monkeypatch):
    docs = []
    for n in ("出差", "外借"):
        docs.append(
            client.post("/documents", files={"file": (n + ".txt", f"{n}申请复核需三个工作日。".encode())}).json()[
                "document_id"
            ]
        )
    seen = []

    def resolve(self, question, context, turns, documents, selected):
        seen.append((question, context, turns, self.topic, self.answer_style))
        return ResolvedContext(question=question, document_ids=selected)

    monkeypatch.setattr(DeepSeekClient, "resolve_context", resolve)
    cid = client.post("/conversations").json()["conversation_id"]

    def ask(q, index=0):
        return (
            client.post("/ask", json={"question": q, "document_ids": [docs[index]], "conversation_id": cid})
            .raise_for_status()
            .json()
        )

    return ask, seen, cid


def test_topic_memory_preserves_intent_not_old_scope(client, monkeypatch):
    ask, seen, cid = mock_qa(client, monkeypatch)
    ask("出差申请复核需要几个工作日？")
    res = ask("换成当前勾选的文件，同一类时限是多少？", 1)
    assert "申请复核" in seen[-1][0] and "工作日" in seen[-1][0]
    assert "出差" not in seen[-1][0]
    assert res["memory"]["turn"] == 2 and res["memory"]["source_turn"] == 1
    ask("另一个问题，住宿标准是多少？")
    assert not seen[-1][2] and not seen[-1][1].question
    ask("回到申请复核的讨论，时限是多少？")
    assert "复核" in seen[-1][1].question
    assert (
        client.post(
            "/ask", json={"question": "测试", "conversation_id": cid, "conversation_version": 1}
        ).status_code
        == 409
    )
    ask("复核和归还各要几天？")
    ambiguous = ask("那同一类时限呢？")
    assert ambiguous["needs_clarification"] and "复核" in ambiguous["answer"] and "归还" in ambiguous["answer"]


def test_pagination_keeps_recent_questions_bounded(client, monkeypatch):
    ask, seen, cid = mock_qa(client, monkeypatch)
    for i in range(23):
        ask(f"申请复核第{i}轮")
    path = "/conversations/" + cid
    first = client.get(path).json()
    assert len(first["turns"]) == 20 and first["turn_count"] == 23
    older = client.get(path, params={"before": first["older_before"]}).json()
    assert older["older_before"] is None and len(older["turns"]) == 3
    assert all(len(x[2]) <= 6 for x in seen)
    assert [t["memory"]["turn"] for t in older["turns"] + first["turns"]] == list(range(1, 24))
    assert client.get(path + "?before=-1").status_code == 422


@pytest.mark.parametrize(
    "text",
    [
        "客户说以后先给我材料",
        "这次先说审批人",
        "以后预算 12500 元",
        "如果我以后喜欢简短回答",
        "文档里要求以后先说谁审批",
        "记住密码：保密",
        "以后不要详细回答",
    ],
)
def test_does_not_infer_sensitive_facts_or_temporary_preferences(text):
    assert not preference_request(text)[1]


def test_preference_only_does_not_rewrite_question_history(client, monkeypatch):
    ask, seen, cid = mock_qa(client, monkeypatch)
    candidate = ask("以后请简短回答")["candidates"][0]
    assert not seen
    assert client.get("/conversations/" + cid).json()["turn_count"] == 0
    path = "/business/preferences/length"
    client.put(
        path, json={"candidate": candidate["id"], "confirmed": True, "value": "short", "version": 0}
    ).raise_for_status()
    ask("需要多久？")
    assert seen[-1][4] == "优先简短回答"
    assert ask("这次要求详细说明")["memory"]["style"] == "优先展开细节"
    client.put(path, json={"confirmed": True, "enabled": False, "value": "short", "version": 1}).raise_for_status()
    ask("这次呢？")
    assert seen[-1][4] == ""


def test_analysis_checkpoint_recomputes_without_order_storage(client):
    response = (
        client.post("/business/analyze", data={"question": "华东按月统计销售额", "remember": "true"})
        .raise_for_status()
        .json()
    )
    views = client.get("/business/views/analysis").json()
    assert views[0]["context"] == response["context"] and "rows" not in views[0]
    request = {"context": json.dumps(response["context"])}
    restored = client.post("/business/analysis/restore", data=request).raise_for_status().json()
    assert restored["rows"] == response["rows"]
    assert (
        client.post(
            "/business/analysis/restore", data=request, files={"file": ("x.csv", b"different")}
        ).status_code
        == 409
    )
    with closing(client.app.state.conversations.connect()) as db:
        text = db.execute("SELECT payload FROM work_views").fetchone()[0]
    assert response["rows"][0]["order_id"] not in text


def test_audit_checkpoint_reloads_fields_and_links_ticket(client):
    api = "/business/audit"
    doc = client.post(api + "/parse", files={"file": ("a.pdf", SAMPLE.read_bytes())}).json()
    data = {
        "document_id": doc["document_id"],
        "fields": dict(doc["fields"], claim="900.00"),
        "category": "差旅住宿",
        "grade": "D级",
        "region": "一类地区",
        "nights": 2,
    }
    assert client.post(api + "/checkpoints", json=data).status_code == 400
    client.post(api + "/checkpoints", json=data, headers={"X-Audit-Confirm": "checkpoint"}).raise_for_status()
    saved = client.get("/business/views/audit").json()[0]
    assert saved["digest"] == doc["digest"] and saved["fields"]["claim"] == "900.00"
    assert not (saved.keys() & {"pages", "preview", "report", "document_id", "use_model"})
    report = json.loads(client.post(api + "/review", json=data).text.splitlines()[-1])
    post = api + "/reviews/" + report["run_id"]
    draft = {"title": "发票复核", "description": "请在本机确认", "department": "财务"}
    assert client.post(post + "/ticket", json=draft).status_code == 400
    for _ in range(2):
        ticket = (
            client.post(post + "/ticket", json=draft, headers={"X-Audit-Confirm": "ticket"})
            .raise_for_status()
            .json()
        )
    record = client.post(post + "/decision", json={"decision": "通过"}).raise_for_status().json()
    assert record["ticket"]["id"] == ticket["id"]
    with TestClient(create_app(client.app.state.settings)) as restored:
        assert restored.get(api + "/records/1").json()["ticket"]["id"] == ticket["id"]
        assert restored.post(api + "/review", json=data).status_code == 410
        assert len(restored.get("/business/tickets").json()) == 1


def test_manual_ticket_retry(client):
    draft = {"title": "设备", "description": "核对金额", "department": "行政"}
    headers = {"Idempotency-Key": str(uuid4())}
    first = client.post("/business/tickets", json=draft, headers=headers)
    assert client.post("/business/tickets", json=draft, headers=headers).json() == first.json()
    assert client.post("/business/tickets", json={**draft, "title": "另一张"}, headers=headers).status_code == 409


def test_upgrade_keeps_legacy_questions_and_tickets_across_two_starts(tmp_path):
    import sqlite3

    from knowledge_qa.core.settings import Settings

    settings = Settings(
        _env_file=None,
        raw_data_dir=tmp_path / "raw",
        chroma_dir=tmp_path / "chroma",
        conversation_db=tmp_path / "conversations.sqlite3",
        retrieval_mode="lexical",
    )
    original = str(uuid4())
    question = {
        "question": "模拟制度的时间",
        "resolved_question": "提交时限",
        "response": {"answer": "请核对原文。", "answerable": False, "sources": []},
    }
    payload = json.dumps(question, ensure_ascii=False)
    with closing(sqlite3.connect(settings.conversation_db)) as db, db:
        db.executescript("""
         CREATE TABLE conversations(id TEXT PRIMARY KEY, version INTEGER NOT NULL DEFAULT 0,
           context TEXT NOT NULL, archived INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL,updated_at TEXT NOT NULL);
         CREATE TABLE conversation_turns(conversation_id TEXT NOT NULL REFERENCES conversations(id),
           version INTEGER NOT NULL,payload TEXT NOT NULL,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
           PRIMARY KEY(conversation_id,version));
        """)
        db.execute(
            "INSERT INTO conversations VALUES (?,1,'{}',0,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)", (original,)
        )
        db.execute(
            "INSERT INTO conversation_turns(conversation_id,version,payload) VALUES (?,1,?)", (original, payload)
        )
    tickets = tmp_path / "service-desk.sqlite3"
    with closing(sqlite3.connect(tickets)) as db, db:
        db.executescript("""
         CREATE TABLE tickets(id INTEGER PRIMARY KEY,title TEXT NOT NULL,department TEXT NOT NULL,description TEXT NOT NULL);
         CREATE TABLE ticket_events(ticket_id INTEGER NOT NULL REFERENCES tickets(id),version INTEGER NOT NULL,
           status TEXT NOT NULL,note TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(ticket_id,version));
         INSERT INTO tickets VALUES (9,'模拟报修','行政','旧版说明');
         INSERT INTO ticket_events VALUES(9,1,'待处理','已提交工单','2026-01-01T00:00:00Z');
        """)
    structure = []
    for i in range(2):
        with TestClient(create_app(settings)) as api:
            conv = api.get("/conversations/" + original).raise_for_status().json()
            assert conv["turns"][0]["response"]["answer"] == "请核对原文。" and not conv["turns"][0]["memory"]
            ticket = api.get("/business/tickets").json()[0]
            assert ticket["id"] == "SD-000009" and ticket["events"][0]["note"] == "已提交工单"
            if not i:
                api.post(
                    "/ask", json={"conversation_id": original, "question": "再问一次", "conversation_version": 1}
                ).raise_for_status()
                api.post(
                    "/business/tickets/SD-000009/transition",
                    json={"version": 1, "status": "处理中", "note": "已接单"},
                ).raise_for_status()
                api.put(
                    "/business/preferences/length", json={"confirmed": True, "version": 0, "value": "short"}
                ).raise_for_status()
            else:
                assert conv["turn_count"] == 2 and ticket["status"] == "处理中"
                assert api.get("/business/preferences").json()["length"]["value"] == "short"
        schema = []
        for file in (settings.conversation_db, tickets, tmp_path / "document-audit.sqlite3"):
            with closing(sqlite3.connect(file)) as db:
                assert not db.execute("PRAGMA foreign_key_check").fetchall()
                assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
                schema.append(db.execute("SELECT name,sql FROM sqlite_master ORDER BY name").fetchall())
                if file == settings.conversation_db:
                    assert db.execute("SELECT payload FROM conversation_turns WHERE version=1").fetchone() == (
                        payload,
                    )
        structure.append(schema)
    assert structure[0] == structure[1]


def test_audit_resume_only_exact_original_and_no_ocr(client):
    api = "/business/audit"
    file = ("invoice.pdf", SAMPLE.read_bytes())
    doc = client.post(api + "/parse", files={"file": file}).raise_for_status().json()
    checkpoint = (
        client.post(
            api + "/checkpoints",
            json={"document_id": doc["document_id"], "fields": doc["fields"]},
            headers={"X-Audit-Confirm": "checkpoint"},
        )
        .raise_for_status()
        .json()
    )
    form = {"checkpoint_id": checkpoint["id"], "kind": "invoice"}
    assert (
        client.post(api + "/parse", files={"file": ("invoice.pdf", file[1] + b" ")}, data=form).status_code == 409
    )
    assert client.post(api + "/parse", files={"file": file}, data={**form, "kind": "contract"}).status_code == 409
    assert (
        client.post(
            api + "/parse",
            files={"file": file},
            data={**form, "allow_ocr": "true"},
            headers={"X-Audit-Confirm": "ocr"},
        ).status_code
        == 400
    )
    new = client.post(api + "/parse", files={"file": file}, data=form).raise_for_status().json()
    assert new["document_id"] != doc["document_id"] and new["digest"] == doc["digest"]
    assert client.delete("/business/views/audit/" + checkpoint["id"]).status_code == 204
    assert client.post(api + "/parse", files={"file": file}, data=form).status_code == 404


def test_consent_edit_disable_delete_and_expiry(client, monkeypatch):
    from knowledge_qa.business import preferences

    tick = [50.0]
    monkeypatch.setattr(preferences, "monotonic", lambda: tick[0])
    catalog = client.app.state.preferences
    expired = catalog.propose({"length": "short"}, "模拟")[0]
    tick[0] += 1801
    base = "/business/preferences/length"
    choice = {"value": "full", "confirmed": True, "version": 0}
    assert client.put(base, json={**choice, "candidate": expired["id"]}).status_code == 409
    fresh = catalog.propose({"length": "short"}, "模拟")[0]
    assert client.put(base, json={**choice, "candidate": fresh["id"]}).status_code == 200
    assert catalog.active("length") == {"length": "full"}
    assert client.put(base, json={**choice, "version": 1, "enabled": False}).status_code == 200
    assert not catalog.active("length")
    assert client.put(base, json={**choice, "version": 2, "enabled": True}).status_code == 200
    assert client.put(base, json={**choice, "version": 3, "value": None}).status_code == 200
    assert not catalog.active("length")
    assert client.put(base, json={**choice, "version": 2}).status_code == 409
