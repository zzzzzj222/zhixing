"""可选真实 OpenSearch 验证；仅写临时 Chroma 对应的独立搜索索引，不调用真实模型。"""

import os
from unittest.mock import Mock

import pytest

from knowledge_qa.core.settings import Settings
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.schemas.rag import Chunk
from knowledge_qa.storage.vectors.chroma import VectorStore

pytestmark = pytest.mark.skipif(not os.getenv("OPENSEARCH_TEST_URL"), reason="未配置 OPENSEARCH_TEST_URL")


@pytest.fixture
def opensearch_http():
    """此文件直连真实服务，其余模型仍由 client fixture 模拟。"""
    return


@pytest.fixture
def search_store(client):
    current = client.app.state.settings
    settings = Settings(_env_file=None, retrieval_mode="hybrid", raw_data_dir=current.raw_data_dir, chroma_dir=current.chroma_dir,
                        opensearch_url=os.environ["OPENSEARCH_TEST_URL"])
    store = VectorStore(settings)
    client.app.state.store = store
    try:
        yield store, settings
    finally:
        store._opensearch._request("DELETE", "", missing_ok=True)


def test_real_service_migration_incremental_updates_scope_and_reopen(search_store, monkeypatch):
    store, settings = search_store
    backend = store._opensearch
    # 直接准备旧版 Chroma 数据，模拟尚未建立搜索索引的已有资料。
    store.collection.add(ids=["a:0"], documents=["设备外借编号 ZX901"], embeddings=[[1.0, 0.0, 0.0]],
                         metadatas=[{"document_id": "a", "filename": "设备.txt", "location": "正文"}])
    store.sync_keywords()
    assert store.search_keywords("zx901", 5)[0].document_id == "a"
    chunks = Mock(wraps=store.chunks)
    monkeypatch.setattr(store, "chunks", chunks)
    assert store.search_keywords("外借", 5)
    assert store.search_keywords("zx901", 5)
    chunks.assert_not_called()
    store.add("b", "财务.txt", [Chunk(text="报销编号 ZX902", location="正文")], [[1.0, 0.0, 0.0]])
    assert store.search_keywords("zx902", 5)[0].document_id == "b"
    assert store.search_keywords("zx902", 5, document_ids=["a"]) == []
    assert store.search_keywords("完全不存在的短语 yz888", 5) == []
    reopened = VectorStore(settings)
    assert reopened.search_keywords("zx901", 5)[0].document_id == "a"
    store.delete("a")
    assert reopened.search_keywords("zx901", 5) == []
    assert reopened.search_keywords("zx902", 5)
    # 搜索库遗失时可以从 Chroma 自动恢复，不重新调用模型。
    backend._request("DELETE", "")
    assert store.search_keywords("zx902", 5)
    store.sync_keywords(force=True)
    assert store.collection.count() == 1


def test_real_service_api_keyword_only_recall_parent_expansion_and_delete(client, search_store, monkeypatch):
    store, _ = search_store
    upload = client.post("/documents", files={"file": (
        "模拟制度.txt", "第一条 设备外借。\n\n凭编号 ZX901 办理，十个工作日内归还。\n\n第二条 其他事项。".encode())})
    assert upload.status_code == 200, upload.text
    document = upload.json()
    monkeypatch.setattr(EmbeddingClient, "embed", lambda *args, **kwargs: [[0.0, 1.0, 0.0]])
    result = client.post("/ask", json={"question": "zx901", "top_k": 1,
                                     "document_ids": [document["document_id"]]})
    assert result.status_code == 200, result.text
    answer = result.json()
    assert answer["answerable"] and answer["sources"][0]["similarity"] is None
    assert "第一条" in answer["sources"][0]["text"]
    assert client.delete(f"/documents/{document['document_id']}").status_code == 204
    assert store.search_keywords("zx901", 5) == []
