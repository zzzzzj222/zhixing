"""证据不足直接拒答；模型生成后再验证引用编号。"""

import re

from knowledge_qa.core.settings import Settings
from knowledge_qa.qa.providers.deepseek import DeepSeekClient
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.retrieval.reranking import Reranker
from knowledge_qa.retrieval.service import retrieve
from knowledge_qa.schemas.rag import AskResponse
from knowledge_qa.storage.vectors.chroma import VectorStore

REFUSAL = "未在知识库中找到足够依据，无法确认。"


def answer_question(question: str, top_k: int, settings: Settings, embedder: EmbeddingClient,
                    store: VectorStore, model: DeepSeekClient, reranker: Reranker,
                    *, document_ids: list[str] | None = None) -> AskResponse:
    """作用：执行检索、生成和引用编号校验；证据不足时拒答。
    参数：question 为问题；top_k 为最大证据数；其余为配置、编码、存储、生成与重排客户端。
    返回：AskResponse，包含答案、是否可回答以及实际引用的来源。
    """
    scope = {"document_ids": document_ids} if document_ids else {}
    sources = retrieve(question, top_k, settings, embedder, store, model, reranker, **scope)
    if not sources:
        return AskResponse(answer=REFUSAL, answerable=False, sources=[])
    result = model.generate(question, sources)
    cited = set(result.citations)
    in_answer = {int(i) for i in re.findall(r"\[(\d+)\]", result.answer)}
    if not result.answerable or not cited or cited != in_answer or not cited <= {s.citation for s in sources}:
        return AskResponse(answer=REFUSAL, answerable=False, sources=[])
    # shortcut: 编号有效不等于语义受证据支持；上线前用独立评测集检查事实与引用。
    return AskResponse(answer=result.answer, answerable=True, sources=[s for s in sources if s.citation in cited])
