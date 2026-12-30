import httpx
import pytest

from conftest import make_docx, make_pdf
from knowledge_qa.qa.providers.deepseek import DeepSeekClient, DeepSeekRejected, GeneratedAnswer, MissingAPIKey
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.retrieval.reranking import Reranker
from knowledge_qa.storage.vectors.chroma import VectorStore


def upload_txt(client):
    """作用：导入模拟制度；client：隔离 API 客户端；返回：上传响应。"""
    return client.post("/documents", files={"file": ("流程.txt", "模拟制度：报销期限为十个工作日。".encode())})


def test_health_and_empty_refusal(client, monkeypatch):
    """作用：空库拒答且不请求模型；client：API 客户端；monkeypatch：替换工具。"""
    def unexpected(*args, **kwargs):
        """作用：阻止意外联网；args、kwargs：调用参数；返回：始终抛出错误。"""
        raise AssertionError("空库不能请求模型")
    monkeypatch.setattr(EmbeddingClient, "embed", unexpected)
    monkeypatch.setattr(DeepSeekClient, "generate", unexpected)
    assert client.get("/health").status_code == 200
    response = client.post("/ask", json={"question": "报销期限？"})
    assert response.status_code == 200
    assert response.json()["answerable"] is False
    assert response.json()["sources"] == []


@pytest.mark.parametrize("filename,content", [("流程.txt", "模拟报销流程".encode()), ("流程.docx", make_docx()), ("policy.pdf", make_pdf())], ids=["txt", "docx", "pdf"])
def test_upload_supported_formats(client, filename, content):
    """作用：验证三个格式的上传接口；client：API 客户端；filename：文件名；content：原文字节。"""
    response = client.post("/documents", files={"file": (filename, content)})
    assert response.status_code == 200, response.text
    assert response.json()["chunks"] > 0


def test_dedup_persistence_and_citations(client):
    """作用：检查幂等上传、原文、持久化重开及引用；client：隔离客户端。"""
    first = upload_txt(client).json()
    assert upload_txt(client).json() == first
    assert len(client.get("/documents").json()) == 1
    settings = client.app.state.settings
    assert (settings.raw_data_dir / f"{first['document_id']}.txt").exists()
    reopened = VectorStore(settings)
    assert reopened.contains(first["document_id"])
    response = client.post("/ask", json={"question": "报销期限？"}).json()
    assert response["answerable"]
    source = response["sources"][0]
    assert source["document_id"] == first["document_id"]
    assert source["filename"] == "流程.txt" and source["citation"] == 1
    assert "十个工作日" in source["text"]


def test_filename_cannot_escape_raw_directory(client):
    """作用：上传文件名不能形成目录穿越；client：隔离客户端。"""
    response = client.post("/documents", files={"file": ("../../evil.txt", b"example text")})
    assert response.status_code == 200
    assert response.json()["filename"] == "evil.txt"
    assert not (client.app.state.settings.raw_data_dir.parent / "evil.txt").exists()


@pytest.mark.parametrize("question,top_k", [("  ", 4), ("报销？", 0), ("报销？", 9)])
def test_request_validation(client, question, top_k):
    """作用：检查问题和召回数量边界；client：客户端；question：问题；top_k：最大召回数。"""
    assert client.post("/ask", json={"question": question, "top_k": top_k}).status_code == 422


def test_upload_limit_and_bad_file(client):
    """作用：检查大小限制与空文件；client：客户端。"""
    client.app.state.settings.max_upload_bytes = 10
    assert client.post("/documents", files={"file": ("large.txt", b"x" * 11)}).status_code == 413
    assert client.post("/documents", files={"file": ("empty.txt", b"")}).status_code == 400


def test_model_refuses_unanswerable_question(client):
    """作用：相关资料不含答案时允许模型拒答；client：隔离客户端。"""
    upload_txt(client)
    result = client.post("/ask", json={"question": "公司股票明天涨多少？"}).json()
    assert result["answerable"] is False


@pytest.mark.parametrize("answer,citations", [("答案[99]", [99]), ("答案", [1]), ("答案[1]", [])])
def test_invalid_citation_fails_closed(client, monkeypatch, answer, citations):
    """作用：伪造、缺失或不一致引用必须拒答；client：客户端；monkeypatch：替换工具；answer：模型文本；citations：编号。"""
    upload_txt(client)
    monkeypatch.setattr(DeepSeekClient, "generate", lambda *args: GeneratedAnswer(answerable=True, answer=answer, citations=citations))
    result = client.post("/ask", json={"question": "报销期限？"}).json()
    assert result["answerable"] is False and result["sources"] == []


def test_embedding_failure_does_not_publish(client, monkeypatch):
    """作用：编码失败不能出现半成品文档；client：客户端；monkeypatch：替换工具。"""
    def fail(*args, **kwargs):
        """作用：模拟本机模型断连；args、kwargs：调用参数；返回：抛出网络异常。"""
        raise httpx.ConnectError("unavailable")
    monkeypatch.setattr(EmbeddingClient, "embed", fail)
    assert upload_txt(client).status_code == 502
    assert client.get("/documents").json() == []


def test_missing_key_is_actionable(client, monkeypatch):
    """作用：缺少云端密钥时返回可处理错误；client：客户端；monkeypatch：替换工具。"""
    upload_txt(client)
    def fail(*args, **kwargs):
        """作用：模拟缺少密钥；args、kwargs：调用参数；返回：抛出密钥缺失错误。"""
        raise MissingAPIKey()
    monkeypatch.setattr(DeepSeekClient, "generate", fail)
    assert client.post("/ask", json={"question": "报销期限？"}).status_code == 503


@pytest.mark.parametrize("status_code,expected", [
    (401, "密钥无效"), (402, "余额不足"), (429, "请求过于频繁"), (400, "HTTP 400"),
])
def test_rejected_upstream_status_is_actionable(client, monkeypatch, status_code, expected):
    """作用：上游拒绝要指出真正原因，不再提示检查 Ollama；client：客户端；monkeypatch：替换生成。
    status_code：上游状态码；expected：用户看到的提示片段。
    """
    upload_txt(client)
    def reject(*args, **kwargs):
        """作用：模拟上游拒绝；args、kwargs：调用参数；返回：抛出携带状态码的拒绝。"""
        raise DeepSeekRejected(status_code)
    monkeypatch.setattr(DeepSeekClient, "generate", reject)
    response = client.post("/ask", json={"question": "报销期限？"})
    assert response.status_code == 503 and expected in response.json()["detail"]


def test_delete_document_removes_vectors_and_original(client):
    """作用：删除后不再参与检索，磁盘上的原文也一起移除；client：隔离客户端。"""
    document = upload_txt(client).json()
    original = client.app.state.settings.raw_data_dir / f"{document['document_id']}.txt"
    assert original.exists()
    assert client.delete(f"/documents/{document['document_id']}").status_code == 204
    assert client.get("/documents").json() == []
    assert not original.exists()
    assert client.post("/ask", json={"question": "报销期限？"}).json()["answerable"] is False
    assert client.delete(f"/documents/{document['document_id']}").status_code == 404


def test_deleted_document_asks_for_a_new_scope_in_conversation(client):
    """作用：会话引用的文档被删除后要求重新选择，不能静默检索别的文档；client：隔离客户端。"""
    first = upload_txt(client).json()["document_id"]
    client.post("/documents", files={"file": ("另一份.txt", "另一份制度：流程见附件。".encode())})
    conversation = client.post("/conversations").json()["conversation_id"]
    assert client.post("/ask", json={"question": "报销期限？", "conversation_id": conversation,
                                     "document_ids": [first]}).json()["answerable"]
    assert client.delete(f"/documents/{first}").status_code == 204
    result = client.post("/ask", json={"question": "那材料呢？", "conversation_id": conversation}).json()
    assert result["needs_clarification"] and "已不在当前知识库" in result["answer"]


def test_low_similarity_does_not_call_generator(client, monkeypatch):
    """作用：无相关证据时不请求生成；client：客户端；monkeypatch：用正交向量模拟无关问题。"""
    upload_txt(client)
    monkeypatch.setattr(EmbeddingClient, "embed", lambda *args, **kwargs: [[0.0, 1.0, 0.0]])
    def unexpected(*args, **kwargs):
        """作用：检测不应发生的生成；args、kwargs：调用参数；返回：抛出测试错误。"""
        raise AssertionError("低相似度不能请求生成")
    monkeypatch.setattr(DeepSeekClient, "generate", unexpected)
    assert client.post("/ask", json={"question": "无关问题？"}).json()["answerable"] is False


def test_keyword_search_recovers_vector_miss_and_sees_new_uploads_and_reopened_store(client, monkeypatch):
    upload_txt(client)
    monkeypatch.setattr(EmbeddingClient, "embed", lambda *args, **kwargs: [[0.0, 1.0, 0.0]])
    assert not client.post("/ask", json={"question": "ZX901"}).json()["answerable"]
    # 新文件使用原向量，使查询仍低于余弦阈值，只能由 OpenSearch 找回。
    monkeypatch.setattr(EmbeddingClient, "embed", lambda *args, **kwargs: [[1.0, 0.0, 0.0]])
    new = client.post("/documents", files={"file": ("编号.txt", "ZX901：报销期限为十个工作日。".encode())}).json()
    monkeypatch.setattr(EmbeddingClient, "embed", lambda *args, **kwargs: [[0.0, 1.0, 0.0]])
    client.app.state.store = VectorStore(client.app.state.settings)
    result = client.post("/ask", json={"question": "ZX901", "document_ids": [new["document_id"]]}).json()
    assert result["answerable"]
    assert result["sources"][0]["similarity"] is None
    assert result["sources"][0]["document_id"] == new["document_id"]
    assert all(s.document_id == new["document_id"]
               for s in client.app.state.store.chunks(document_ids=[new["document_id"]]))


def test_reranker_failure_returns_error_without_committing_conversation(client, monkeypatch):
    upload_txt(client)
    conversation = client.post("/conversations").json()
    def fail(*args):
        raise ValueError("Reranker unavailable")
    monkeypatch.setattr(Reranker, "rank", fail)
    response = client.post("/ask", json={"question": "报销期限？", "conversation_id": conversation["conversation_id"]})
    assert response.status_code == 502
    assert "Reranker" in response.json()["detail"]
    assert client.get(f"/conversations/{conversation['conversation_id']}").json() == conversation
