import json
from unittest.mock import Mock

import httpx
import pytest

from conftest import SearchServer
from knowledge_qa.core.settings import Settings
from knowledge_qa.retrieval import opensearch
from knowledge_qa.retrieval.opensearch import KeywordSearchError, OpenSearchIndex
from knowledge_qa.schemas.rag import Source


def source(doc="a", text="设备外借 ZX901"):
    return Source(citation=0, chunk_id=f"{doc}:0", document_id=doc, filename="制度.txt",
                  location="正文", text=text, similarity=None, parent_id="parent:1")


@pytest.fixture
def backend(opensearch_http, tmp_path):
    settings = Settings(_env_file=None, chroma_dir=tmp_path)
    index = OpenSearchIndex(settings, "collection")
    return index, opensearch_http.setdefault(index.name, SearchServer())


def test_existing_corpus_builds_once_then_searches_chinese_and_filters_scope(backend):
    index, server = backend
    load = Mock(return_value=[source(), source("b")])
    assert index.prepare("v1", load) is index
    index.prepare("v1", load)
    load.assert_called_once()
    hits = index.search("外借 zx901", 5, document_ids=["a"])
    assert [s.document_id for s in hits] == ["a"]
    assert hits[0].parent_id == "parent:1" and hits[0].similarity is None
    assert index.search("伙食补助", 5) == []
    assert index.search("？！", 5) == []
    assert index.search("外借", 5, document_ids=[]) == []
    mapping = json.loads(server.requests[1].content)["mappings"]
    assert mapping["properties"]["body"]["analyzer"] == "whitespace"


def test_incremental_update_and_delete_do_not_reload_entire_corpus(backend):
    index, server = backend
    index.prepare("v1", lambda: [source(), source("b")])
    load_all = Mock(side_effect=AssertionError("No full rebuild needed"))
    index.update("v1", "v2", "a", lambda: [source(text="报销 ZX902")], load_all)
    assert index.search("zx901", 5, document_ids=["a"]) == []
    assert index.search("zx902", 5)[0].document_id == "a"
    index.update("v2", "v3", "a", lambda: [], load_all)
    assert index.search("zx902", 5) == []
    assert index.search("zx901", 5)[0].document_id == "b"
    assert server.marker == "v3"


def test_partial_bulk_failure_never_marks_ready_and_retry_rebuilds(backend):
    index, server = backend
    server.fail_bulk = True
    with pytest.raises(KeywordSearchError, match="部分"):
        index.prepare("v1", lambda: [source(), source("b")])
    assert server.marker is None
    server.fail_bulk = False
    index.prepare("v1", lambda: [source(), source("b")])
    assert server.marker == "v1" and len(index.search("外借", 5)) == 2


def test_failed_incremental_write_is_repaired_from_source_of_truth(backend):
    index, server = backend
    index.prepare("v1", lambda: [source()])
    server.fail_bulk = True
    with pytest.raises(KeywordSearchError):
        index.update("v1", "v2", "a", lambda: [source(text="ZX902")], lambda: [])
    assert server.marker is None
    server.fail_bulk = False
    index.prepare("v2", lambda: [source(text="ZX902")])
    assert index.search("zx901", 5) == []
    assert index.search("zx902", 5)


def test_failed_delete_or_force_rebuild_cannot_leave_ready_marker(backend):
    index, server = backend
    index.prepare("v1", lambda: [source()])
    server.fail_delete = True
    with pytest.raises(KeywordSearchError):
        index.rebuild("v1", [])
    assert server.marker is None


@pytest.mark.parametrize("payload", [
    {"timed_out": True, "_shards": {"failed": 0}, "hits": {"hits": []}},
    {"timed_out": False, "_shards": {"failed": 1}, "hits": {"hits": []}},
    {"timed_out": False, "_shards": {"failed": 0}, "hits": {"hits": [{"_source": {"source": {}}}]}},
    {"timed_out": False, "_shards": {"failed": 0}, "hits": {"hits": [{"_source": {"source": source("b").model_dump()}}]}},
])
def test_incomplete_malformed_or_out_of_scope_search_is_rejected(backend, payload):
    index, server = backend
    server.search_override = payload
    with pytest.raises(KeywordSearchError):
        index.search("外借", 5, document_ids=["a"])


@pytest.mark.parametrize("status,body", [(503, {}), (200, []), (200, "not-json")])
def test_http_or_protocol_error_is_reported_without_credentials(monkeypatch, status, body):
    def request(method, url, **kwargs):
        return httpx.Response(status, content=(body.encode() if isinstance(body, str) else json.dumps(body).encode()),
                              request=httpx.Request(method, url))

    monkeypatch.setattr(opensearch.httpx, "request", request)
    index = OpenSearchIndex(Settings(_env_file=None, opensearch_username="user", opensearch_password="secret"), "c")
    with pytest.raises(KeywordSearchError) as error:
        index.prepare("v", lambda: [])
    assert "secret" not in str(error.value)


def test_endpoint_is_validated():
    with pytest.raises(ValueError):
        Settings(_env_file=None, opensearch_url="not-a-url")


@pytest.mark.parametrize("payload", [{}, {"_source": []}, {"_source": {"revision": 1}}])
def test_malformed_revision_is_reported_as_keyword_service_error(backend, monkeypatch, payload):
    index, _ = backend
    monkeypatch.setattr(index, "_request", lambda *args, **kwargs: payload)
    with pytest.raises(KeywordSearchError, match="版本"):
        index.prepare("v1", lambda: [])
