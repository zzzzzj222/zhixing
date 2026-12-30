import json

import httpx
import pytest

from knowledge_qa.core.settings import Settings
from knowledge_qa.qa.prompts.system import SYSTEM_PROMPT
from knowledge_qa.qa.prompts.retrieval import RETRIEVAL_PROMPT
from knowledge_qa.qa.providers.deepseek import DeepSeekClient, DeepSeekRejected
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingInputTooLong
from knowledge_qa.schemas.rag import Source
from knowledge_qa.schemas.rag import AskResponse, DocumentInfo
from knowledge_qa.schemas.conversation import ContextState, ConversationTurn


def test_embedding_request_and_query_instruction(monkeypatch):
    """作用：核对本地编码请求与问题侧指令；monkeypatch：替换 HTTP 传输，禁止真实联网。"""
    requests = []
    real_client = httpx.Client
    def handler(request):
        """作用：模拟 Ollama；request：HTTP 请求；返回：有效向量响应。"""
        requests.append(json.loads(request.content))
        return httpx.Response(200, json={"embeddings": [[1.0, 0.0]]})
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    embedder = EmbeddingClient(Settings(_env_file=None))
    assert embedder.embed(["制度原文"]) == [[1.0, 0.0]]
    embedder.embed(["餐补多少？"], query=True)
    assert requests[0]["input"] == ["制度原文"]
    assert requests[1]["input"][0].startswith("Instruct:")
    assert requests[0]["truncate"] is False


def test_deepseek_request_and_json_validation(monkeypatch):
    """作用：核对云端模型名、禁用思考、证据 JSON；monkeypatch：替换网络，使用虚构测试密钥。"""
    requests = []
    real_client = httpx.Client
    def handler(request):
        """作用：模拟 DeepSeek 正常响应；request：请求；返回：包含可验证 JSON 的回答。"""
        requests.append(json.loads(request.content))
        content = json.dumps({"answerable": True, "answer": "120 元。[1]", "citations": [1]})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    settings = Settings(_env_file=None, deepseek_api_key="fictional-test-key")
    source = Source(citation=1, chunk_id="d:0", document_id="d", filename="模拟.txt", location="全文", text="补贴 120 元", similarity=0.8)
    result = DeepSeekClient(settings).generate("补贴多少？", [source])
    assert result.answerable and result.citations == [1]
    assert requests[0]["model"] == "deepseek-flash"
    assert requests[0]["thinking"] == {"type": "disabled"}
    assert requests[0]["messages"][0] == {"role": "system", "content": SYSTEM_PROMPT}
    evidence = json.loads(requests[0]["messages"][1]["content"])["evidence"]
    assert evidence[0]["text"] == source.text


def test_deepseek_retries_transient_failure_then_succeeds(monkeypatch):
    """作用：限流一次后自动重试成功；monkeypatch：替换 HTTP 传输与等待，不联网也不拖慢测试。"""
    requests = []
    real_client = httpx.Client
    def handler(request):
        """作用：第一次返回 429，之后返回有效计划；request：请求；返回：模拟响应。"""
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(429, json={"error": "rate limited"})
        content = json.dumps({"queries": ["报销期限？"]})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setattr("knowledge_qa.qa.providers.deepseek.time.sleep", lambda seconds: None)
    model = DeepSeekClient(Settings(_env_file=None, deepseek_api_key="fictional-test-key"))
    assert model.plan_retrieval("报销期限？").queries == ["报销期限？"]
    assert len(requests) == 2


@pytest.mark.parametrize("status_code", [401, 402])
def test_deepseek_reports_rejected_requests_without_retrying(monkeypatch, status_code):
    """作用：密钥或余额问题立即报错，不浪费重试；monkeypatch：替换 HTTP 响应；status_code：上游状态码。"""
    requests = []
    real_client = httpx.Client
    def handler(request):
        """作用：模拟上游拒绝；request：请求；返回：无余额或密钥无效。"""
        requests.append(json.loads(request.content))
        return httpx.Response(status_code, json={"error": "rejected"})
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    model = DeepSeekClient(Settings(_env_file=None, deepseek_api_key="fictional-test-key"))
    with pytest.raises(DeepSeekRejected) as error:
        model.plan_retrieval("报销期限？")
    assert error.value.status_code == status_code and len(requests) == 1


def test_embedding_rejects_empty_vectors(monkeypatch):
    """作用：无效向量不进入向量库；monkeypatch：替换 HTTP 响应。"""
    real_client = httpx.Client
    def handler(request):
        """作用：模拟错误向量响应；request：请求；返回：空向量。"""
        return httpx.Response(200, json={"embeddings": [[]]})
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    with pytest.raises(ValueError):
        EmbeddingClient(Settings(_env_file=None)).embed(["原文"])


@pytest.mark.parametrize("message,error", [("input length exceeds maximum context length", EmbeddingInputTooLong),
                                          ("invalid model parameter", httpx.HTTPStatusError)])
def test_only_context_overflow_is_classified_as_splittable(monkeypatch, message, error):
    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(
        transport=httpx.MockTransport(lambda request: httpx.Response(400, json={"error": message})), **kwargs))
    with pytest.raises(error):
        EmbeddingClient(Settings(_env_file=None)).embed(["原文"])


@pytest.mark.parametrize("queries", [
    [" 上海C级员工未获批准时的报销要求 ", "上海C级员工的报销材料"],
    ["甲", "乙", "丙", "丁", "戊"],
])
def test_retrieval_plan_request_and_query_validation(monkeypatch, queries):
    requests = []
    real_client = httpx.Client
    def handler(request):
        requests.append(json.loads(request.content))
        content = json.dumps({"queries": queries})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    model = DeepSeekClient(Settings(_env_file=None, deepseek_api_key="fictional-test-key"))
    question = "上海C级员工未获批准时能否报销以及准备哪些材料"
    result = model.plan_retrieval(question)
    assert result.queries == [query.strip() for query in queries]
    assert requests[0]["messages"][0] == {"role": "system", "content": RETRIEVAL_PROMPT}
    assert json.loads(requests[0]["messages"][1]["content"]) == {"question": question}
    assert requests[0]["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize("result", [
    {}, {"queries": []}, {"queries": ["   "]}, {"queries": [123]},
    {"queries": ["甲", "乙", "丙", "丁", "戊", "己"]}, {"queries": ["问" * 4001]},
    {"queries": ["期限？"], "answer": "模型不应回答"},
])
def test_retrieval_plan_rejects_invalid_output(monkeypatch, result):
    model = DeepSeekClient(Settings(_env_file=None))
    monkeypatch.setattr(model, "_complete", lambda *args, **kwargs: json.dumps(result))
    with pytest.raises(ValueError):
        model.plan_retrieval("期限和材料？")


def test_context_request_has_bounded_user_history_but_no_old_answers(monkeypatch):
    requests = []
    real_client = httpx.Client
    def handler(request):
        requests.append(json.loads(request.content))
        content = json.dumps({"question": "上海C级员工的报销期限？", "document_ids": ["d"],
                              "conditions": ["上海", "C级"], "clarification": ""})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]})
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    model = DeepSeekClient(Settings(_env_file=None, deepseek_api_key="fictional-test-key"))
    turns = [ConversationTurn(question=f"问题{i}", resolved_question="之前的问题",
                              response=AskResponse(answer="历史错误答案不可作为证据", answerable=False, sources=[]))
             for i in range(9)]
    result = model.resolve_context("那上海呢？", ContextState(conditions=["C级"]), turns,
                                   [DocumentInfo(document_id="d", filename="差旅.txt", chunks=1)], ["d"])
    assert result.conditions == ["上海", "C级"]
    payload = json.loads(requests[0]["messages"][1]["content"])
    assert len(payload["history"]) == 6 and payload["history"][0]["question"] == "问题3"
    assert all(set(item) == {"question"} for item in payload["history"])
    assert "历史错误答案" not in json.dumps(requests, ensure_ascii=False)
    assert payload["documents"] == [{"document_id": "d", "filename": "差旅.txt"}]


@pytest.mark.parametrize("result", [
    {"question": "期限？", "document_ids": ["unknown"]},
    {"question": "期限？", "document_ids": []},
    {"question": "期限？", "clarification": "选哪份？", "document_ids": ["d"]},
])
def test_context_rejects_unknown_documents_changed_scope_or_invalid_result(monkeypatch, result):
    model = DeepSeekClient(Settings(_env_file=None))
    monkeypatch.setattr(model, "_complete", lambda *args, **kwargs: json.dumps(result))
    with pytest.raises(ValueError):
        model.resolve_context("期限？", ContextState(), [],
                              [DocumentInfo(document_id="d", filename="差旅.txt", chunks=1)], ["d"])
