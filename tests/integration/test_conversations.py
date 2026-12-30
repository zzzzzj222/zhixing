from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from knowledge_qa.main import create_app
from knowledge_qa.qa.providers.deepseek import DeepSeekClient, GeneratedAnswer, RetrievalPlan
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.schemas.conversation import ResolvedContext


def upload(client, filename="差旅制度.txt"):
    return client.post("/documents", files={"file": (filename, "报销期限为十个工作日。".encode())}).json()["document_id"]


def create(client):
    response = client.post("/conversations")
    assert response.status_code == 201
    return response.json()["conversation_id"]


def test_context_is_resolved_before_retrieval_and_survives_app_restart(client, monkeypatch):
    doc_id = upload(client)
    conversation_id = create(client)
    seen = []
    def resolve(self, question, context, turns, documents, selected):
        seen.append((question, context, turns))
        return ResolvedContext(question="C级员工在上海出差的报销期限？", document_ids=[doc_id], conditions=["C级", "上海"])
    monkeypatch.setattr(DeepSeekClient, "resolve_context", resolve)
    planned = []
    def plan(self, question):
        planned.append(question)
        return RetrievalPlan(queries=[question])
    monkeypatch.setattr(DeepSeekClient, "plan_retrieval", plan)
    generated = []
    def generate(self, question, sources):
        generated.append((question, sources))
        return GeneratedAnswer(answerable=True, answer="十个工作日。[1]", citations=[1])
    monkeypatch.setattr(DeepSeekClient, "generate", generate)
    for question in ("C级员工在上海出差的报销期限？", "那需要多久？"):
        response = client.post("/ask", json={"question": question, "conversation_id": conversation_id})
        assert response.status_code == 200 and response.json()["answerable"]
    assert seen[1][1].conditions == ["C级", "上海"]
    assert seen[1][2][0].question == "C级员工在上海出差的报销期限？"
    assert generated[1][0] == "C级员工在上海出差的报销期限？"
    assert planned == ["C级员工在上海出差的报销期限？"] * 2
    with TestClient(create_app(client.app.state.settings)) as restarted:
        saved = restarted.get(f"/conversations/{conversation_id}").json()
    assert saved["version"] == 2 and len(saved["turns"]) == 2
    assert saved["context"]["conditions"] == ["C级", "上海"]


def test_unknown_reference_clarifies_then_user_can_complete_it(client, monkeypatch):
    doc_id = upload(client)
    conversation_id = create(client)
    calls = []
    def resolve(self, question, context, turns, documents, selected):
        calls.append(context)
        if not turns:
            return ResolvedContext(clarification="你指的是哪两份制度？")
        return ResolvedContext(question="差旅制度的报销期限？", document_ids=[doc_id])
    monkeypatch.setattr(DeepSeekClient, "resolve_context", resolve)
    result = client.post("/ask", json={"question": "这两份制度呢？", "conversation_id": conversation_id}).json()
    assert result["needs_clarification"] and not result["answerable"] and result["sources"] == []
    result = client.post("/ask", json={"question": "只查差旅制度的报销期限", "conversation_id": conversation_id}).json()
    assert result["answerable"] and not result["needs_clarification"]
    assert calls[1].clarification == "你指的是哪两份制度？"


def test_document_selection_restricts_sources_and_is_saved(client):
    first = upload(client)
    second = upload(client, "报销流程.txt")
    conversation_id = create(client)
    result = client.post("/ask", json={"question": "报销期限？", "conversation_id": conversation_id,
                                       "document_ids": [second]}).json()
    assert result["answerable"]
    assert {s["document_id"] for s in result["sources"]} == {second}
    context = client.get(f"/conversations/{conversation_id}").json()["context"]
    assert context["selected_document_ids"] == [second] and first not in context["document_ids"]


def test_new_conversation_has_no_prior_state(client, monkeypatch):
    upload(client)
    a, b = create(client), create(client)
    client.post("/ask", json={"question": "上海C级员工的报销期限？", "conversation_id": a})
    seen = []
    def resolve(self, question, context, turns, documents, selected):
        seen.append((context, turns))
        return ResolvedContext(clarification="请说明地区和员工级别")
    monkeypatch.setattr(DeepSeekClient, "resolve_context", resolve)
    client.post("/ask", json={"question": "那标准是多少？", "conversation_id": b})
    assert seen[0][0].question == "" and seen[0][1] == []
    assert client.get(f"/conversations/{a}").json()["version"] == 1


def test_model_failure_does_not_publish_partial_context(client, monkeypatch):
    upload(client)
    conversation_id = create(client)
    def fail(*args):
        raise httpx.ConnectError("offline")
    monkeypatch.setattr(DeepSeekClient, "resolve_context", fail)
    assert client.post("/ask", json={"question": "报销期限？", "conversation_id": conversation_id}).status_code == 502
    saved = client.get(f"/conversations/{conversation_id}").json()
    assert saved["turns"] == [] and saved["context"]["question"] == "" and saved["version"] == 0


def test_stateless_requests_remain_stateless_and_do_not_resolve_context(client, monkeypatch):
    upload(client)
    def unexpected(*args):
        raise AssertionError("无会话的旧接口不能调用上下文模型")
    monkeypatch.setattr(DeepSeekClient, "resolve_context", unexpected)
    assert client.post("/ask", json={"question": "报销期限？"}).json()["answerable"]


@pytest.mark.parametrize("failure", [ValueError("invalid plan"), httpx.ConnectError("offline")])
def test_plan_failure_returns_error_without_retrieving_or_saving_context(client, monkeypatch, failure):
    upload(client)
    conversation_id = create(client)
    def fail(*args, **kwargs):
        raise failure
    def unexpected(*args, **kwargs):
        raise AssertionError("无有效计划时不能检索或生成回答")
    monkeypatch.setattr(DeepSeekClient, "plan_retrieval", fail)
    monkeypatch.setattr(EmbeddingClient, "embed", unexpected)
    monkeypatch.setattr(DeepSeekClient, "generate", unexpected)
    for scope in ({}, {"conversation_id": conversation_id}):
        assert client.post("/ask", json={"question": "期限及材料", **scope}).status_code == 502
    saved = client.get(f"/conversations/{conversation_id}").json()
    assert saved["version"] == 0 and saved["turns"] == []


def test_budget_exhaustion_clarifies_instead_of_silently_losing_documents(client):
    ids = [upload(client, f"制度{i}.txt") for i in range(2)]
    result = client.post("/ask", json={"question": "分别是什么？", "top_k": 1,
                                       "conversation_id": create(client), "document_ids": ids}).json()
    assert result["needs_clarification"] and "预算" in result["answer"]


def test_invalid_ids_and_missing_conversations_are_rejected(client):
    assert client.get(f"/conversations/{uuid4()}").status_code == 404
    assert client.get("/conversations/../../.env").status_code == 404
    assert client.post("/ask", json={"question": "期限？", "conversation_id": str(uuid4())}).status_code == 404
    assert client.post("/ask", json={"question": "期限？", "document_ids": ["missing"]}).status_code == 422
    assert client.post("/ask", json={"question": "期限？", "conversation_id": "../../.env"}).status_code == 422


def test_database_errors_return_actionable_response(client, monkeypatch):
    import sqlite3
    def fail(*args):
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(client.app.state.conversations, "create", fail)
    assert client.post("/conversations").status_code == 503


@pytest.mark.parametrize("conflict,status", [(True, 409), (False, 503)])
def test_failed_commit_returns_error_without_saving_the_turn(client, monkeypatch, conflict, status):
    import sqlite3
    from knowledge_qa.storage.metadata.sqlite import ConversationConflict
    upload(client)
    conversation_id = create(client)
    def fail(*args):
        if conflict:
            raise ConversationConflict()
        raise sqlite3.OperationalError("locked")
    monkeypatch.setattr(client.app.state.conversations, "append", fail)
    response = client.post("/ask", json={"question": "期限？", "conversation_id": conversation_id})
    assert response.status_code == status
    saved = client.get(f"/conversations/{conversation_id}").json()
    assert saved["version"] == 0 and saved["turns"] == []
