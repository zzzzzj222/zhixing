from unittest.mock import Mock

import pytest

from knowledge_qa.retrieval.opensearch import KeywordSearchError
from knowledge_qa.schemas.rag import Chunk
from knowledge_qa.storage.vectors.chroma import VectorStore


def add(store, doc_id, text):
    store.add(doc_id, f"{doc_id}.txt", [Chunk(text=text, location="正文")], [[1.0, 0.0, 0.0]])


def test_queries_reuse_remote_index_and_same_count_updates_are_synced(client, monkeypatch):
    store = client.app.state.store
    add(store, "a", "外借审批 ZX901")
    assert store.client.get_collection(store.collection_name).configuration["hnsw"]["space"] == "cosine"
    chunks = Mock(wraps=store.chunks)
    monkeypatch.setattr(store, "chunks", chunks)
    assert store.search_keywords("zx901", 5)
    assert store.search_keywords("外借", 5)
    assert chunks.call_count == 0
    add(store, "a", "报销审批 ZX902")
    assert store.collection.count() == 1
    assert store.search_keywords("zx901", 5) == []
    assert store.search_keywords("zx902", 5)
    assert chunks.call_count == 1
    store.delete("a")
    assert store.search_keywords("zx902", 5) == []


def test_reopened_store_detects_another_store_revision(client):
    store = client.app.state.store
    add(store, "a", "外借 ZX901")
    reopened = VectorStore(client.app.state.settings)
    assert reopened.search_keywords("zx901", 5)
    store.delete("a")
    add(store, "b", "报销 ZX902")
    assert reopened.search_keywords("zx901", 5) == []
    assert reopened.search_keywords("zx902", 5)[0].document_id == "b"


def test_scope_restriction_and_empty_scope(client):
    store = client.app.state.store
    add(store, "a", "外借 ZX901")
    add(store, "b", "外借 ZX902")
    assert [s.document_id for s in store.search_keywords("外借", 5, document_ids=["a"])] == ["a"]
    assert store.search_keywords("外借", 5, document_ids=[]) == []


def test_failed_chroma_write_advances_revision_and_repairs_search_index(client, monkeypatch):
    store = client.app.state.store
    add(store, "a", "外借 ZX901")
    assert store.search_keywords("zx901", 5)
    revision = store._keyword_revision()
    monkeypatch.setattr(store.collection, "upsert", Mock(side_effect=ValueError("write failed")))
    with pytest.raises(ValueError):
        add(store, "a", "外借 ZX902")
    assert store._keyword_revision() != revision
    assert store.search_keywords("zx901", 5)
    assert not store.search_keywords("zx902", 5)


def test_upload_retry_repairs_failed_keyword_sync_without_reembedding(client):
    store = client.app.state.store
    store._opensearch = Mock()
    store._opensearch.update.side_effect = KeywordSearchError("unavailable")
    files = {"file": ("制度.txt", "外借审批 ZX901".encode())}
    first = client.post("/documents", files=files)
    assert first.status_code == 503 and "重传" in first.json()["detail"]
    document = store.documents()[0]
    retry = client.post("/documents", files=files)
    assert retry.status_code == 200 and retry.json()["document_id"] == document.document_id
    store._opensearch.prepare.assert_called_once()


def test_keyword_failure_does_not_return_an_answer_or_commit_conversation(client):
    store = client.app.state.store
    add(store, "a", "报销十个工作日")
    store._opensearch = Mock()
    store._opensearch.prepare.side_effect = KeywordSearchError("关键词搜索服务不可用")
    conversation = client.post("/conversations").json()
    response = client.post("/ask", json={"question": "报销期限？", "conversation_id": conversation["conversation_id"]})
    assert response.status_code == 503 and "关键词" in response.json()["detail"]
    assert client.get(f"/conversations/{conversation['conversation_id']}").json() == conversation


def test_delete_cleans_original_even_when_keyword_sync_fails(client):
    document = client.post("/documents", files={"file": ("制度.txt", "外借 ZX901".encode())}).json()
    store = client.app.state.store
    store._opensearch = Mock()
    store._opensearch.update.side_effect = KeywordSearchError("unavailable")
    response = client.delete(f"/documents/{document['document_id']}")
    assert response.status_code == 503
    assert not store.contains(document["document_id"])
    assert not list(store.raw_data_dir.glob(f"{document['document_id']}.*"))
