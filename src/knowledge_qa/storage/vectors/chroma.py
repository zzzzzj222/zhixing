"""本地 Chroma；显式提供向量，避免它偷偷下载默认模型。"""

import hashlib
import json
from threading import RLock
from uuid import uuid4

import chromadb
from chromadb.config import Settings as ChromaSettings

from knowledge_qa.core.settings import Settings
from knowledge_qa.ingestion.chunking import CHUNKING_VERSION
from knowledge_qa.retrieval.lexical import ENCODER, BM25Index
from knowledge_qa.retrieval.opensearch import OpenSearchIndex
from knowledge_qa.schemas.rag import Chunk, DocumentInfo, Source, TextUnit
from knowledge_qa.storage.files.local import save_original

# shortcut: 当前嵌入式 Chroma 仅支持单进程写入；多实例部署前改用服务端存储及共享写入协调。
_KEYWORD_LOCK = RLock()


class VectorStore:
    def __init__(self, settings: Settings):
        """作用：打开持久化 Chroma，并选择对应模型及切块策略的集合。
        参数：settings 为配置，提供数据库目录、模型名和切块设置。
        返回：无；数据在本地目录中保存。
        """
        self.client = chromadb.PersistentClient(
            path=str(settings.chroma_dir), settings=ChromaSettings(anonymized_telemetry=False)
        )
        # 模型、分块策略改变后使用独立集合，防止不同向量空间混用。
        lexical = settings.retrieval_mode == "lexical"
        self.raw_data_dir = settings.raw_data_dir / "lexical" if lexical else settings.raw_data_dir
        encoder = ENCODER if lexical else settings.embedding_model
        query_mode = "lexical" if lexical else "qwen-query-v1"
        signature = f"{encoder}|{settings.chunk_size}|{query_mode}|{CHUNKING_VERSION}"
        self.collection_name = "knowledge_" + hashlib.sha256(signature.encode()).hexdigest()[:16]
        self.collection = self.client.get_or_create_collection(
            self.collection_name, metadata={"hnsw:space": "cosine", "embedding_model": encoder},
            embedding_function=None,
        )
        self._opensearch = None if lexical else OpenSearchIndex(settings, self.collection_name)
        self._bm25: BM25Index | None = None

    def _keyword_revision(self) -> str:
        metadata = self.client.get_collection(self.collection_name, embedding_function=None).metadata or {}
        return metadata.get("keyword_revision", "legacy")

    def _advance_keyword_revision(self) -> tuple[str, str]:
        metadata = self.client.get_collection(self.collection_name, embedding_function=None).metadata or {}
        previous = metadata.get("keyword_revision", "legacy")
        revision = uuid4().hex
        # 距离配置已保存在 collection.configuration，Chroma 禁止在 modify 中再次提交它。
        metadata.pop("hnsw:space", None)
        self.collection.modify(metadata={**metadata, "keyword_revision": revision})
        return previous, revision

    def _keyword_index(self, *, force: bool = False) -> BM25Index | OpenSearchIndex:
        """调用方持有 _KEYWORD_LOCK。其他实例写入后也会检测到集合版本变化。"""
        revision = self._keyword_revision()
        if self._opensearch is None:
            if force or self._bm25 is None or self._bm25.revision != revision:
                self._bm25 = BM25Index(revision, self.chunks())
            return self._bm25
        if force:
            self._opensearch.rebuild(revision, self.chunks())
            return self._opensearch
        return self._opensearch.prepare(revision, self.chunks)

    def search_keywords(self, question: str, top_k: int, *, document_ids: list[str] | None = None) -> list[Source]:
        """索引版本读取、构建和关键词查询与本进程的文档变更串行，避免读取半成品。"""
        if document_ids == []:
            return []
        with _KEYWORD_LOCK:
            return self._keyword_index().search(question, top_k, document_ids=document_ids)

    def sync_keywords(self, *, force: bool = False) -> None:
        """从现有 Chroma 同步关键词索引，不重新解析或调用 Embedding。"""
        with _KEYWORD_LOCK:
            self._keyword_index(force=force)

    def _update_keywords(self, previous: str, revision: str, document_id: str):
        if self._opensearch is None:
            self._bm25 = None
            return
        self._opensearch.update(previous, revision, document_id,
                                lambda: self.chunks(document_ids=[document_id]), self.chunks)

    def documents(self) -> list[DocumentInfo]:
        """作用：从块元数据汇总已入库文档。
        参数：无额外参数。
        返回：包含文档 ID、文件名和块数的 DocumentInfo 列表。
        """
        documents: dict[str, DocumentInfo] = {}
        for metadata in self.collection.get(include=["metadatas"])["metadatas"] or []:
            doc_id = metadata["document_id"]
            if doc_id not in documents:
                documents[doc_id] = DocumentInfo(document_id=doc_id, filename=metadata["filename"], chunks=0)
            documents[doc_id].chunks += 1
        return list(documents.values())

    def contains(self, document_id: str) -> bool:
        """作用：检查文档是否已经进入当前索引，用于重复上传去重。
        参数：document_id 为文件名和内容共同计算的 SHA-256。
        返回：已存在为 True，否则为 False。
        """
        return bool(self.collection.get(where={"document_id": document_id}, limit=1)["ids"])

    def delete(self, document_id: str) -> None:
        """作用：删除一份文档的全部文本块与向量。
        参数：document_id 为文件名和内容共同计算的 SHA-256。
        返回：无；文档不在集合中时不报错，已有会话保存的引用原文不受影响。
        """
        with _KEYWORD_LOCK:
            previous, revision = self._advance_keyword_revision()
            self.collection.delete(where={"document_id": document_id})
            (self.raw_data_dir / f"{document_id}.{self.collection_name}.parents.json").unlink(missing_ok=True)
            self._update_keywords(previous, revision, document_id)

    def chunks(self, *, document_ids: list[str] | None = None) -> list[Source]:
        """读取当前集合及指定范围的原文快照，供 OpenSearch 同步使用。"""
        filters = {"where": {"document_id": {"$in": document_ids}}} if document_ids else {}
        result = self.collection.get(include=["documents", "metadatas"], **filters)
        return [Source(citation=0, chunk_id=chunk_id, text=text, similarity=None, **metadata)
                for chunk_id, text, metadata in zip(result["ids"], result["documents"], result["metadatas"], strict=True)]

    def add(self, document_id: str, filename: str, chunks: list[Chunk], vectors: list[list[float]]) -> None:
        """作用：一次写入或更新文档的文本块、向量和来源信息。
        参数：document_id 为文档标识；filename 为展示名；chunks 为切块结果；vectors 为逐块向量。
        返回：无；同一块 ID 重试不会新增重复块。
        """
        if len(chunks) != len(vectors):
            raise ValueError("文本块和向量数量不一致")
        with _KEYWORD_LOCK:
            previous, revision = self._advance_keyword_revision()
            parents, metadatas = {}, []
            for chunk in chunks:
                metadata = {"document_id": document_id, "filename": filename, "location": chunk.location}
                if chunk.parent:
                    fingerprint = hashlib.sha256((chunk.parent.location + "\0" + chunk.parent.text).encode()).hexdigest()
                    parent_id = f"{document_id}:parent:{fingerprint}"
                    parents[parent_id] = chunk.parent.model_dump()
                    metadata["parent_id"] = parent_id
                metadatas.append(metadata)
            save_original(self.raw_data_dir, document_id, f".{self.collection_name}.parents.json",
                          json.dumps(parents, ensure_ascii=False).encode())
            self.collection.upsert(
                ids=[f"{document_id}:{c.index}" for c in chunks],
                documents=[c.text for c in chunks], embeddings=vectors,
                metadatas=metadatas,
            )
            self._update_keywords(previous, revision, document_id)

    def expand_parents(self, sources: list[Source], *, max_bytes: int = 32_000) -> list[Source]:
        """作用：子块命中后取回父条款并去重，超出证据预算的父块保留命中子块。
        参数：sources 为排序后的子块；max_bytes 为单个父块UTF-8字节预算；返回：可直接引用的证据。
        """
        parents, expanded, seen = {}, [], set()
        for source in sources:
            if source.parent_id:
                if source.document_id not in parents:
                    path = self.raw_data_dir / f"{source.document_id}.{self.collection_name}.parents.json"
                    if not path.exists():
                        raise ValueError("父块文件缺失，请重新入库该文档")
                    parents[source.document_id] = json.loads(path.read_text(encoding="utf-8"))
                record = parents[source.document_id].get(source.parent_id)
                if record is None:
                    raise ValueError("父子块关联缺失，请重新入库该文档")
                parent = TextUnit.model_validate(record)
                if len(parent.text.encode()) <= max_bytes:
                    source = source.model_copy(update={"chunk_id": source.parent_id, "parent_id": None,
                                                       "text": parent.text, "location": parent.location})
            if source.chunk_id not in seen:
                expanded.append(source)
                seen.add(source.chunk_id)
        return expanded

    def search(self, vector: list[float], top_k: int, min_similarity: float,
               *, document_ids: list[str] | None = None) -> list[Source]:
        """作用：按余弦距离检索并过滤低相似度证据。
        参数：vector 为问题向量；top_k 为最大召回块数；min_similarity 为最低余弦相似度。
        返回：按相关度排列并附带引用编号的 Source 列表；相似度不是答案正确率。
        """
        count = self.collection.count()
        if not count:
            return []
        filters = {"where": {"document_id": {"$in": document_ids}}} if document_ids else {}
        result = self.collection.query(query_embeddings=[vector], n_results=min(top_k, count), **filters)
        sources = []
        for chunk_id, text, metadata, distance in zip(
            result["ids"][0], result["documents"][0], result["metadatas"][0], result["distances"][0], strict=True
        ):
            similarity = 1 - distance
            if similarity >= min_similarity:
                sources.append(Source(citation=len(sources) + 1, chunk_id=chunk_id, text=text,
                                      similarity=round(similarity, 4), **metadata))
        return sources
