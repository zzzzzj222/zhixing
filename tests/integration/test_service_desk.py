"""服务台仅使用内置模拟制度和独立的临时工单库，不调用在线服务。"""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier

import pytest

from knowledge_qa.business import tickets
from knowledge_qa.business.tickets import (
    Draft,
    TicketConflict,
    TicketStore,
    Transition,
    triage,
)

URL = "/business/tickets"
FORM = {"title": "电脑故障", "description": "笔记本黑屏", "department": "行政"}


@pytest.mark.parametrize(("question", "department", "phrase"), [
    ("我的报销材料不全怎么办？", "财务", "补齐后重新提交"),
    ("公司电脑坏了怎么报修？", "行政", "24小时"),
    ("出差后几天内要报销？", "财务", "15个工作日"),
    ("境外差旅报销时限", "财务", "10个工作日"),
    ("差旅借款核销期限", "财务", "10个工作日"),
    ("申请电脑需要什么材料？", "行政", "设备申领单"),
    ("职级变更要向谁同步？", "人事", "人力资源部"),
])
def test_suggestions_are_supported_by_original_samples(question, department, phrase):
    suggested = triage(question)
    assert suggested.department == department and phrase in suggested.answer
    assert any(phrase in source.text for source in suggested.sources)
    assert all(source.location and source.filename for source in suggested.sources)


def test_triage_never_creates_a_ticket_and_unknowns_go_to_staff(client, tmp_path, monkeypatch):
    for text, department in [("电脑登录权限申请", "IT"), ("未知请求", "综合服务台"), ("请假几天？", "人事")]:
        result = client.post("/business/triage", json={"question": text}).json()
        assert result["department"] == department
        assert not result["sources"] and "人工" in result["answer"]
    monkeypatch.setattr(tickets, "ROOT", tmp_path)
    response = client.post("/business/triage", json={"question": "报销材料不齐怎么办？"}).json()
    assert not response["sources"] and response["department"] == "财务"
    assert client.get(URL).json() == []


def test_ticket_persistence_reopen_and_order(client):
    first = client.post(URL, json=FORM)
    assert first.status_code == 201
    ticket = first.json()
    assert ticket["id"] == "SD-000001" and ticket["version"] == 1
    second = client.post(URL, json={**FORM, "title": "另一台设备故障"}).json()
    assert client.get(URL).json() == [second, ticket]
    endpoint = f"{URL}/{ticket['id']}/transition"
    for step, (status, note) in enumerate([("处理中", "已接单"), ("已解决", "更换显示器"), ("待处理", "故障复发")], 1):
        updated = client.post(endpoint, json={"version": step, "status": status, "note": note})
        assert updated.status_code == 200
        ticket = updated.json()
        assert ticket["status"] == status and ticket["version"] == step + 1
        assert ticket["events"][-1] == {"created_at": ticket["updated_at"], "status": status, "note": note}
    assert [event["status"] for event in ticket["events"]] == ["待处理", "处理中", "已解决", "待处理"]
    assert client.get(URL).json() == [ticket, second]
    store = TicketStore(client.app.state.tickets.path)
    assert [t.model_dump() for t in store.list()] == [ticket, second]
    assert client.get("/conversations").json() == []


def test_validation_and_conflict(client):
    for changes in ({"title": "  "}, {"department": "其他"}, {"status": "已解决"}, {"description": "x" * 4001}):
        assert client.post(URL, json={**FORM, **changes}).status_code == 422
    assert client.post("/business/triage", json={"question": "\n"}).status_code == 422
    ticket = client.post(URL, json=FORM).json()
    change = {"version": 1, "note": "处理记录", "status": "处理中"}
    endpoint = f"{URL}/{ticket['id']}/transition"
    assert client.post(f"{URL}/SD-000099/transition", json=change).status_code == 404
    assert client.post(endpoint, json={**change, "status": "已解决"}).status_code == 409
    assert client.post(endpoint, json={**change, "note": " "}).status_code == 422
    assert client.post(endpoint, json={**change, "version": True}).status_code == 422
    assert client.post(endpoint, json=change).status_code == 200
    assert client.post(endpoint, json=change).status_code == 409
    assert len(client.get(URL).json()[0]["events"]) == 2


def test_transaction_rolls_back_if_event_write_fails(client):
    with closing(client.app.state.tickets.connect()) as db:
        db.execute("""CREATE TRIGGER fail_on_insert BEFORE INSERT ON ticket_events
                      BEGIN SELECT RAISE(ABORT, 'test'); END""")
    assert client.post(URL, json=FORM).status_code == 503
    with closing(client.app.state.tickets.connect()) as db:
        assert not db.execute("SELECT * FROM tickets").fetchall()


def test_parallel_updates_are_serialized(tmp_path):
    store = TicketStore(tmp_path / "service-desk.sqlite3")
    created = store.create(Draft(**FORM))
    gate = Barrier(2)

    def process(note):
        gate.wait(timeout=5)
        try:
            return store.transition(created.id, Transition(version=1, status="处理中", note=note))
        except TicketConflict:
            return None

    with ThreadPoolExecutor(2) as workers:
        results = list(workers.map(process, ("第一次提交", "第二次提交")))
    assert results.count(None) == 1
    assert store.list() == [ticket for ticket in results if ticket is not None]


def test_schema_idempotence_and_integrity(tmp_path):
    path = tmp_path / "service-desk.sqlite3"
    initial = TicketStore(path).create(Draft(**FORM))
    store = TicketStore(path)
    assert store.list() == [initial]
    with closing(store.connect()) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert [column["name"] for column in db.execute("PRAGMA table_info(ticket_events)") if column["pk"]] == [
            "ticket_id", "version"]
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO ticket_events VALUES (2, 1, '待处理', '不存在', 'now')")
        with pytest.raises(sqlite3.IntegrityError):
            db.execute("INSERT INTO ticket_events SELECT * FROM ticket_events")
