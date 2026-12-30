"""默认模式测试使用真实临时 Chroma，只模拟 DeepSeek 返回，禁止本地模型与外部索引。"""

import json

import pytest
from fastapi.testclient import TestClient

from knowledge_qa.core.settings import Settings
from knowledge_qa.main import create_app
from knowledge_qa.qa.providers.deepseek import DeepSeekClient
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.retrieval.lexical import matching_sources, tokens, vector
from knowledge_qa.retrieval.opensearch import OpenSearchIndex
from knowledge_qa.retrieval.reranking import Reranker
from knowledge_qa.schemas.rag import Source
from knowledge_qa.storage.vectors.chroma import VectorStore


@pytest.fixture
def lexical_client(tmp_path, monkeypatch):
    def blocked(*args, **kwargs):
        pytest.fail("默认模式不应请求 Ollama、OpenSearch、BGE 或真实云端模型")

    monkeypatch.delenv("RETRIEVAL_MODE", raising=False)
    monkeypatch.setattr(EmbeddingClient, "embed", blocked)
    monkeypatch.setattr(OpenSearchIndex, "_request", blocked)
    monkeypatch.setattr(Reranker, "rank", blocked)
    monkeypatch.setattr(DeepSeekClient, "_complete", blocked)
    settings = Settings(_env_file=None, raw_data_dir=tmp_path / "raw", chroma_dir=tmp_path / "chroma",
                        conversation_db=tmp_path / "history.sqlite3", reranker_cache_dir=tmp_path / "models")
    assert settings.retrieval_mode == "lexical"
    with TestClient(create_app(settings)) as client:
        yield client
    assert not settings.reranker_cache_dir.exists()


def upload(client, filename, text):
    response = client.post("/documents", files={"file": (filename, text.encode())})
    assert response.status_code == 200, response.text
    return response.json()["document_id"]


def test_ask_uses_only_cloud_planning_and_generation(lexical_client, monkeypatch):
    client = lexical_client
    a = upload(client, "财务.txt", "第一条 差旅报销。\n\n员工需要在十五个工作日内提交申请。")
    b = upload(client, "设备.txt", "设备维修请填写工单 ZX901。")
    calls = []

    def complete(self, prompt, payload, **kwargs):
        calls.append(payload)
        if "evidence" not in payload:
            return json.dumps({"queries": ["差旅报销提交申请"]})
        return json.dumps({"answerable": True, "answer": "十五个工作日内。[1]", "citations": [1]})

    monkeypatch.setattr(DeepSeekClient, "_complete", complete)
    response = client.post("/ask", json={"question": "出差后多久交单？"})
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["answerable"] and answer["sources"][0]["document_id"] == a
    assert "十五个工作日" in answer["sources"][0]["text"]
    assert len(calls) == 2 and calls[-1]["evidence"][0]["filename"] == "财务.txt"
    for question, scope in [("差旅报销", [b]), ("zx901", [a]), ("星际航行", []), ("？！", [])]:
        refused = client.post("/ask", json={"question": question, "top_k": 1, "document_ids": scope}).json()
        assert refused["answerable"] is False and not refused["sources"]
    assert len(calls) == 2  # top_k=1 跳过规划，无证据时也不调用生成。


def test_reopen_sync_scope_and_delete_protect_old_files(lexical_client, monkeypatch):
    client = lexical_client
    settings = client.app.state.settings
    store = client.app.state.store
    name, text = "流程.txt", "纸质凭证编号 ZX901"
    doc_id = upload(client, name, text)
    assert store.raw_data_dir == settings.raw_data_dir / "lexical"
    assert (store.raw_data_dir / f"{doc_id}.txt").read_text() == text
    monkeypatch.setenv("RETRIEVAL_MODE", "hybrid")
    legacy = VectorStore(Settings(_env_file=None, chroma_dir=settings.chroma_dir, raw_data_dir=settings.raw_data_dir))
    assert legacy.collection_name != store.collection_name
    legacy.collection.add(ids=[doc_id + ":0"], embeddings=[[1.0]], documents=[text],
                          metadatas=[{"document_id": doc_id, "filename": name, "location": "正文"}])
    original = settings.raw_data_dir / f"{doc_id}.txt"
    original.write_text(text)

    reopened = VectorStore(settings)
    assert reopened.search_keywords("zx901", 5)[0].document_id == doc_id
    assert upload(client, name, text) == doc_id
    assert reopened.collection.count() == 1
    second = upload(client, "其它.txt", "纸质凭证编号 ZX902")
    assert reopened.search_keywords("zx902", 5)[0].document_id == second
    assert reopened.search_keywords("zx902", 5, document_ids=[doc_id]) == []
    assert reopened.search_keywords("纸质", 5, document_ids=[]) == []
    assert client.delete(f"/documents/{doc_id}").status_code == 204
    assert not list(store.raw_data_dir.glob(f"{doc_id}.*"))
    assert not reopened.search_keywords("zx901", 5)
    assert reopened.search_keywords("zx902", 5)[0].document_id == second
    assert original.read_text() == text and legacy.contains(doc_id)


def test_lexical_tokens_and_collision_guard():
    terms = list(tokens("设备归还 ＺＸ９０１"))
    assert terms == ["设备", "备归", "归还", "zx901"]
    assert vector("ZX901") == vector("ｚｘ901")
    unrelated = Source(citation=0, chunk_id="1", document_id="a", filename="说明.txt",
                       text="下班关灯", location="第一段", similarity=0.99)
    assert matching_sources("设备归还", [unrelated]) == []


def test_sample_document_recall_at_five_without_model(lexical_client, monkeypatch):
    """固定原问题，只检验指定来源文件是否进入前 5 条证据，不评判回答正确性。"""
    from knowledge_qa.core.settings import ROOT
    from knowledge_qa.qa.providers.deepseek import RetrievalPlan
    from knowledge_qa.retrieval.service import retrieve

    state = lexical_client.app.state
    monkeypatch.setattr(state.model, "plan_retrieval", lambda question: RetrievalPlan(queries=[question]))
    cases = json.loads((ROOT / "eval/datasets/smoke.json").read_text(encoding="utf-8"))
    for name in sorted({case["source_filename"] for case in cases if case["answerable"]}):
        path = ROOT / "data/samples" / name
        response = lexical_client.post("/documents", files={"file": (name, path.read_bytes())})
        assert response.status_code == 200, response.text
    misses = []
    for case in cases:
        if case["answerable"]:
            sources = retrieve(case["question"], 5, state.settings, state.embedder, state.store, state.model, state.reranker)
            if not any(s.filename == case["source_filename"] for s in sources):
                misses.append(case["question"])
    assert not misses, misses
