"""测试使用临时索引和确定性模型，绝不访问真实 API 或现有知识库。"""

import json
from io import BytesIO

import httpx
import pytest
from docx import Document
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from knowledge_qa.core.settings import Settings
from knowledge_qa.main import create_app
from knowledge_qa.qa.providers.deepseek import (
    DeepSeekClient,
    GeneratedAnswer,
    RetrievalPlan,
)
from knowledge_qa.retrieval import opensearch
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.retrieval.reranking import Reranker
from knowledge_qa.schemas.conversation import ResolvedContext


def make_docx() -> bytes:
    """作用：生成包含段落和表格的测试 Word；参数：无；返回：DOCX 字节。"""
    doc = Document()
    doc.add_paragraph("模拟制度：员工应在出差结束后十个工作日内提交报销申请。")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "所需材料"
    table.cell(0, 1).text = "发票和审批单"
    stream = BytesIO()
    doc.save(stream)
    return stream.getvalue()


def make_pdf() -> bytes:
    """作用：生成两页文字型测试 PDF；参数：无；返回：PDF 字节，不依赖外部字体。"""
    writer = PdfWriter()
    for text in ("SIMULATED POLICY - DEMO ONLY", "Travel allowance is 120 yuan per day."):
        page = writer.add_blank_page(width=595, height=842)
        font = DictionaryObject({NameObject("/Type"): NameObject("/Font"),
                                 NameObject("/Subtype"): NameObject("/Type1"),
                                 NameObject("/BaseFont"): NameObject("/Helvetica")})
        page[NameObject("/Resources")] = DictionaryObject({NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})})
        stream = DecodedStreamObject()
        stream.set_data(f"BT /F1 12 Tf 50 780 Td ({text}) Tj ET".encode("ascii"))
        page[NameObject("/Contents")] = writer._add_object(stream)
    output = BytesIO()
    writer.write(output)
    return output.getvalue()


@pytest.fixture
def client(tmp_path, monkeypatch, opensearch_http):
    """作用：创建隔离 API 客户端；tmp_path：临时目录；monkeypatch：替换联网方法的测试工具。"""
    def embed(self, texts, *, query=False):
        """作用：提供稳定的模拟向量；texts：待编码文本；query：是否为问题；返回：等长向量列表。"""
        return [[1.0, 0.0, 0.0] for _ in texts]

    def generate(self, question, sources):
        """作用：模拟有依据回答与拒答；question：问题；sources：检索证据；返回：结构化模型结果。"""
        if "股票" in question:
            return GeneratedAnswer(answerable=False, answer="没有依据", citations=[])
        return GeneratedAnswer(answerable=True, answer="报销期限是十个工作日。[1]", citations=[1])

    monkeypatch.setattr(EmbeddingClient, "embed", embed)
    monkeypatch.setattr(DeepSeekClient, "generate", generate)
    monkeypatch.setattr(Reranker, "rank", lambda self, question, sources: sources)
    monkeypatch.setattr(DeepSeekClient, "plan_retrieval", lambda self, question: RetrievalPlan(queries=[question]))
    monkeypatch.setattr(DeepSeekClient, "resolve_context", lambda self, question, context, turns, documents, selected:
                        ResolvedContext(question=question, document_ids=selected))
    settings = Settings(_env_file=None, retrieval_mode="hybrid", raw_data_dir=tmp_path / "raw", chroma_dir=tmp_path / "chroma",
                        conversation_db=tmp_path / "conversations.sqlite3")
    with TestClient(create_app(settings)) as test_client:
        yield test_client


class SearchServer:
    """只模拟 HTTP 协议与故障；真实排序由可选的真实服务测试验证。"""

    def __init__(self):
        self.exists = False
        self.marker = None
        self.documents = {}
        self.requests = []
        self.fail_bulk = False
        self.fail_delete = False
        self.search_override = None

    def handle(self, request):
        self.requests.append(request)
        path = request.url.path.split("/", 2)[-1]
        body = json.loads(request.content) if request.content and path != "_bulk" else None
        status = 200
        if path == "_doc/__ready__":
            if request.method == "GET":
                status = 200 if self.marker else 404
                data = {"_source": {"revision": self.marker}}
            elif request.method == "DELETE":
                self.marker = None
                data = {"result": "deleted"}
            else:
                self.marker = body["revision"]
                data = {"result": "created"}
        elif path == "_delete_by_query":
            if not self.fail_delete:
                doc_id = body["query"].get("term", {}).get("document_id")
                self.documents = {k: v for k, v in self.documents.items()
                                  if doc_id is not None and v["document_id"] != doc_id}
            data = {"timed_out": False, "failures": [{"cause": "failed"}] if self.fail_delete else []}
        elif path == "_bulk":
            lines = request.content.decode().splitlines()
            items = []
            for i in range(0, len(lines), 2):
                self.documents[json.loads(lines[i])["index"]["_id"]] = json.loads(lines[i + 1])
                items.append({"index": {"status": 201}})
                if self.fail_bulk:
                    break
            data = {"errors": self.fail_bulk, "items": items}
        elif path == "_search":
            if self.search_override is not None:
                data = self.search_override
            else:
                query = body["query"]["bool"]
                terms = set(query["must"][0]["match"]["body"]["query"].split())
                scope = query.get("filter", [{"terms": {"document_id": None}}])[0]["terms"]["document_id"]
                hits = [{"_source": {"source": v["source"]}} for v in self.documents.values()
                        if (scope is None or v["document_id"] in scope) and terms.intersection(v["body"].split())]
                data = {"timed_out": False, "_shards": {"failed": 0}, "hits": {"hits": hits[:body["size"]]}}
        elif request.method == "PUT":
            status = 400 if self.exists else 200
            data = ({"error": {"type": "resource_already_exists_exception"}} if self.exists
                    else {"acknowledged": True})
            self.exists = True
        else:
            raise AssertionError(f"Unexpected request: {request.method} {request.url}")
        return httpx.Response(status, json=data, request=request)


@pytest.fixture
def opensearch_http(monkeypatch):
    servers = {}

    def request(method, url, **kwargs):
        kwargs.pop("trust_env")
        name = httpx.URL(url).path.split("/")[1]
        server = servers.setdefault(name, SearchServer())
        with httpx.Client(transport=httpx.MockTransport(server.handle)) as client:
            return client.request(method, url, **kwargs)

    monkeypatch.setattr(opensearch.httpx, "request", request)
    return servers
