"""双路召回与 RRF 融合。默认纯算法，旧模型检索仅用于显式选择的 hybrid 模式。"""

from itertools import zip_longest

from knowledge_qa.core.settings import Settings
from knowledge_qa.qa.providers.deepseek import DeepSeekClient
from knowledge_qa.retrieval import lexical
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.retrieval.reranking import Reranker
from knowledge_qa.schemas.rag import Source
from knowledge_qa.storage.vectors.chroma import VectorStore


def select_sources(sources: list[Source], limit: int, document_ids: list[str] | None) -> list[Source]:
    """按当前排名截取，优先给每份指定文档保留一块，避免比较所需文档被挤掉。"""
    required = {}
    for source in sources:
        if document_ids and source.document_id in document_ids:
            required.setdefault(source.document_id, source.chunk_id)
    chosen = set(required.values())
    for source in sources:
        if len(chosen) >= limit:
            break
        chosen.add(source.chunk_id)
    return [source for source in sources if source.chunk_id in chosen][:limit]


def retrieve(question: str, top_k: int, settings: Settings, embedder: EmbeddingClient, store: VectorStore,
             model: DeepSeekClient, reranker: Reranker, *, document_ids: list[str] | None = None) -> list[Source]:
    """各查询双路召回、RRF 融合与重排，再交替去重，保留子问题覆盖与最终证据预算。"""
    if not store.collection.count():
        return []
    queries = list(dict.fromkeys([*model.plan_retrieval(question).queries, question])) if top_k > 1 else [question]
    use_lexical = settings.retrieval_mode == "lexical"
    vectors = [lexical.vector(query) for query in queries] if use_lexical else embedder.embed(queries, query=True)
    ranked_groups = []
    scopes = [[doc_id] for doc_id in document_ids] if document_ids else [None]
    for query, vector in zip(queries, vectors, strict=True):
        scores = {}
        candidates = {}
        for scope in scopes:
            groups = [store.search(vector, settings.retrieval_candidate_k, settings.min_similarity, document_ids=scope),
                      store.search_keywords(query, settings.retrieval_candidate_k, document_ids=scope)]
            for group in groups:
                for rank, source in enumerate(group, 1):
                    # RRF 使用名次，避免直接相加 BM25 分数与余弦相似度。
                    scores[source.chunk_id] = scores.get(source.chunk_id, 0) + 1 / (60 + rank)
                    old = candidates.get(source.chunk_id)
                    if old is None or (source.similarity is not None and
                                       (old.similarity is None or source.similarity > old.similarity)):
                        candidates[source.chunk_id] = source
        if candidates:
            fused = sorted(candidates.values(), key=lambda source: scores[source.chunk_id], reverse=True)
            pool = select_sources(fused, settings.retrieval_candidate_k, document_ids)
            ranked_groups.append(lexical.matching_sources(query, pool) if use_lexical else reranker.rank(query, pool))
    # 对每个查询重排后轮询，避免用整句重排时第一问挤掉其他子问题的证据。
    ranked = []
    seen = set()
    for row in zip_longest(*ranked_groups):
        for source in row:
            if source is not None and source.chunk_id not in seen:
                seen.add(source.chunk_id)
                ranked.append(source)
    ranked = store.expand_parents(ranked, max_bytes=96_000 // top_k)
    selected = select_sources(ranked, top_k, document_ids)
    if sum(len(source.text.encode()) for source in selected) > 96_000:
        raise ValueError("命中段落超出回答证据预算，请减少 top_k 或缩小文档范围")
    return [source.model_copy(update={"citation": i}) for i, source in enumerate(selected, 1)]
