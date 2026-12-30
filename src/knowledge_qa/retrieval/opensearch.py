"""OpenSearch 倒排索引；复用 jieba 分词，Chroma 保留文本与向量的主副本。"""

import hashlib
import json
from collections.abc import Callable

import httpx
import jieba

from knowledge_qa.core.settings import Settings
from knowledge_qa.schemas.rag import Source


def tokenize(text: str) -> list[str]:
    """按中文搜索模式分词并统一英文大小写，忽略空白和纯标点。"""
    return [word for word in jieba.lcut_for_search(text.casefold()) if any(c.isalnum() for c in word)]


class KeywordSearchError(RuntimeError):
    pass


class OpenSearchIndex:
    def __init__(self, settings: Settings, collection: str):
        self.url = str(settings.opensearch_url).rstrip("/")
        self.auth = ((settings.opensearch_username, settings.opensearch_password.get_secret_value())
                     if settings.opensearch_username else None)
        namespace = hashlib.sha256(str(settings.chroma_dir).encode()).hexdigest()[:12]
        self.name = f"knowledge-qa-{namespace}-{collection}-jieba-v1"

    def _request(self, method: str, path: str, *, missing_ok=False, exists_ok=False, **kwargs):
        try:
            response = httpx.request(method, f"{self.url}/{self.name}/{path}".rstrip("/"),
                                     auth=self.auth, timeout=60, trust_env=False, **kwargs)
            if missing_ok and response.status_code == 404:
                return None
            data = response.json()
            if (exists_ok and response.status_code == 400 and isinstance(data, dict)
                    and isinstance(data.get("error"), dict)
                    and data["error"].get("type") == "resource_already_exists_exception"):
                return data
            response.raise_for_status()
            if not isinstance(data, dict):
                raise ValueError("Expected JSON object")
            return data
        except (httpx.HTTPError, ValueError) as exc:
            raise KeywordSearchError("关键词搜索服务不可用或响应异常，请检查 OpenSearch 后重试") from exc

    def _create(self):
        self._request("PUT", "", exists_ok=True, json={
            "settings": {"number_of_shards": 1, "number_of_replicas": 0},
            "mappings": {"dynamic": False, "properties": {
                "body": {"type": "text", "analyzer": "whitespace"},
                "document_id": {"type": "keyword"},
                "source": {"type": "object", "enabled": False},
            }},
        })

    def _ready_revision(self):
        marker = self._request("GET", "_doc/__ready__", missing_ok=True)
        if marker is None:
            return None
        source = marker.get("_source")
        if not isinstance(source, dict) or not isinstance(source.get("revision"), str):
            raise KeywordSearchError("关键词索引版本响应异常，请检查 OpenSearch 后重试")
        return source["revision"]

    def _invalidate(self):
        self._request("DELETE", "_doc/__ready__", missing_ok=True, params={"refresh": "true"})

    def _delete(self, query):
        result = self._request("POST", "_delete_by_query", params={"refresh": "true"}, json={"query": query})
        if result.get("timed_out") is not False or result.get("failures") != []:
            raise KeywordSearchError("关键词索引清理未完成，请重试同步")

    def _write(self, sources: list[Source]):
        for start in range(0, len(sources), 250):
            lines = []
            batch = sources[start:start + 250]
            for source in batch:
                chunk_id = hashlib.sha256(source.chunk_id.encode()).hexdigest()
                lines.append(json.dumps({"index": {"_id": chunk_id}}))
                lines.append(json.dumps({
                    "document_id": source.document_id,
                    "body": " ".join(tokenize(f"{source.filename}\n{source.location}\n{source.text}")),
                    "source": source.model_dump(),
                }, ensure_ascii=False))
            result = self._request("POST", "_bulk", content=("\n".join(lines) + "\n").encode(),
                                   headers={"Content-Type": "application/x-ndjson"})
            items = result.get("items")
            if result.get("errors") is not False or not isinstance(items, list) or len(items) != len(batch):
                raise KeywordSearchError("部分关键词索引写入失败，请重试同步")

    def _mark_ready(self, revision: str):
        # 单分片上的 refresh 同时发布此前批量写入与完成标志。
        self._request("PUT", "_doc/__ready__", params={"refresh": "true"}, json={"revision": revision})

    def rebuild(self, revision: str, sources: list[Source]):
        self._create()
        self._invalidate()
        self._delete({"match_all": {}})
        self._write(sources)
        self._mark_ready(revision)

    def prepare(self, revision: str, load: Callable[[], list[Source]]):
        if self._ready_revision() != revision:
            self.rebuild(revision, load())
        return self

    def update(self, previous: str, revision: str, document_id: str,
               load: Callable[[], list[Source]], load_all: Callable[[], list[Source]]):
        if self._ready_revision() != previous:
            self.rebuild(revision, load_all())
            return
        self._invalidate()
        self._delete({"term": {"document_id": document_id}})
        self._write(load())
        self._mark_ready(revision)

    def search(self, question: str, top_k: int, *, document_ids: list[str] | None = None) -> list[Source]:
        tokens = tokenize(question)
        if not tokens or document_ids == []:
            return []
        query = {"must": [{"match": {"body": {"query": " ".join(tokens), "operator": "or"}}}]}
        if document_ids is not None:
            query["filter"] = [{"terms": {"document_id": document_ids}}]
        data = self._request("POST", "_search", json={
            "size": top_k, "query": {"bool": query}, "_source": ["source"],
        })
        try:
            if data.get("timed_out") is not False or data["_shards"]["failed"]:
                raise ValueError("Incomplete search")
            sources = [Source.model_validate(hit["_source"]["source"]) for hit in data["hits"]["hits"]]
            if document_ids is not None and any(s.document_id not in document_ids for s in sources):
                raise ValueError("Out of scope hit")
            return [s.model_copy(update={"similarity": None, "rerank_score": None}) for s in sources]
        except (KeyError, TypeError, ValueError) as exc:
            raise KeywordSearchError("关键词搜索结果不完整或范围异常，未使用这些结果") from exc
