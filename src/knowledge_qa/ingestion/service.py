"""入库编排：解析 → 切块 → 编码 → 保存原文和向量。"""

import hashlib
from pathlib import Path, PureWindowsPath

from knowledge_qa.core.settings import Settings
from knowledge_qa.ingestion.chunking import split_oversized, split_sections
from knowledge_qa.ingestion.parsers.documents import parse_document
from knowledge_qa.retrieval.embeddings.ollama import (
    EmbeddingClient,
    EmbeddingInputTooLong,
)
from knowledge_qa.retrieval.lexical import vector
from knowledge_qa.schemas.rag import Chunk, DocumentInfo
from knowledge_qa.storage.files.local import save_original
from knowledge_qa.storage.vectors.chroma import VectorStore


def encode_chunks(chunks: list[Chunk], embedder: EmbeddingClient) -> tuple[list[Chunk], list[list[float]]]:
    """作用：分批编码，只有实际超限才定位并递归拆分对应段落，保留全文父块。
    参数：chunks 为结构块；embedder 为编码客户端；返回：最终编号块及一一对应向量。
    """
    encoded, vectors = [], []

    def encode(batch):
        """作用：定位超限单块并递归处理；参数：待编码批次；返回：无，累积有效结果。"""
        try:
            result = embedder.embed([c.text for c in batch])
        except EmbeddingInputTooLong:
            if len(batch) == 1:
                encode(split_oversized(batch[0]))
            else:
                middle = len(batch) // 2
                encode(batch[:middle])
                encode(batch[middle:])
            return
        if len(result) != len(batch):
            raise ValueError("Embedding 返回数量与文本块不一致")
        for chunk, embedding in zip(batch, result, strict=True):
            encoded.append(chunk.model_copy(update={"index": len(encoded)}))
            vectors.append(embedding)

    for start in range(0, len(chunks), 16):
        encode(chunks[start:start + 16])
    return encoded, vectors


def ingest(filename: str, content: bytes, settings: Settings, embedder: EmbeddingClient, store: VectorStore) -> DocumentInfo:
    """作用：串联文档解析、切块、编码和持久化，相同文件重复上传直接返回已有记录。
    参数：filename 为上传名称；content 为原文字节；settings 为配置；embedder 为编码客户端；store 为向量库。
    返回：DocumentInfo，包含文档 ID、展示文件名及块数。
    """
    filename = PureWindowsPath(filename).name
    if not filename or len(filename) > 255:
        raise ValueError("文件名为空或超过 255 个字符")
    if not content:
        raise ValueError("不能上传空文件")
    if len(content) > settings.max_upload_bytes:
        raise ValueError("文件超过上传大小限制")
    # 文档 ID = sha256(文件名 + \0 + 内容)：同名同内容重复上传会得到同一 ID，供下一行去重。
    # 它是原文文件名（raw_data_dir/{id}{后缀}）、块 ID（{id}:{序号}）和块元数据 document_id 的共同主键，
    # 问答时按它限定文档范围、引用回溯原文。
    document_id = hashlib.sha256(filename.encode() + b"\0" + content).hexdigest()
    if store.contains(document_id):
        store.sync_keywords()
        return next(d for d in store.documents() if d.document_id == document_id)
    # 切块、编码、保存原文和向量。
    chunks = split_sections(parse_document(filename, content), settings.chunk_size, settings.chunk_overlap)
    if settings.retrieval_mode == "lexical":
        vectors = [vector(chunk.text) for chunk in chunks]
    else:
        chunks, vectors = encode_chunks(chunks, embedder)
    save_original(store.raw_data_dir, document_id, Path(filename).suffix.lower(), content)
    store.add(document_id, filename, chunks, vectors)
    return DocumentInfo(document_id=document_id, filename=filename, chunks=len(chunks))
