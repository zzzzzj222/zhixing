import pytest

from scripts.evaluate_conversations import DATASET, load_dataset, run_turn
from knowledge_qa.qa.providers.deepseek import DeepSeekClient
from knowledge_qa.schemas.conversation import ResolvedContext


def test_frozen_conversations_cover_scopes_clarification_isolation_and_restart():
    data = load_dataset(DATASET)
    turns = [t for c in data["conversations"] for t in c["turns"]]
    assert len(data["conversations"]) == 9 and len(turns) == 28
    assert sum(t["expected"]["needs_clarification"] for t in turns) == 2
    assert sum(t.get("restart_before", False) for t in turns) == 2
    assert any(len(t["selected_documents"]) == 2 for t in turns)


@pytest.mark.parametrize("clarify", [False, True])
def test_turn_records_real_api_commit_and_keeps_review_pending(client, monkeypatch, clarify):
    uploaded = client.post("/documents", files={"file": ("制度.txt", "报销期限为十个工作日。".encode())})
    doc_id = uploaded.json()["document_id"]
    cid = client.post("/conversations").json()["conversation_id"]

    def resolve(model, question, context, turns, documents, selected):
        return ResolvedContext(clarification="请说明对象") if clarify else ResolvedContext(question=question, document_ids=selected)

    monkeypatch.setattr(DeepSeekClient, "resolve_context", resolve)
    turn = {"id": "check", "question": "报销期限？", "selected_documents": ["制度.txt"],
            "expected": {"document_names": None if clarify else ["制度.txt"],
                         "gold_evidence": [] if clarify else [{"filename": "制度.txt", "quotes": ["十个工作日"]}]}}
    result = run_turn(client, turn, cid, {"制度.txt": doc_id})
    assert result["http_status"] == 200 and all(result["structural_checks"].values())
    assert result["after"]["version"] == 1
    assert result["actual"]["needs_clarification"] is clarify
    assert result["retrieval_ok"] is (None if clarify else True)
    assert "queries" not in result["trace"] if clarify else result["trace"]["queries"] == ["报销期限？"]
    assert "expected" not in result["request"] and "expected" not in result["trace"]["context_input"]
    assert all(result["review"][key] is None for key in ("context_ok", "answer_ok", "citations_support", "overall_ok"))
