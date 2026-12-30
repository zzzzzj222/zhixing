"""从指定旧集合的原文件重建当前结构索引；保留旧集合，不切换运行中的服务。"""

import argparse
import hashlib
import json
from datetime import datetime
from pathlib import Path

from knowledge_qa.core.settings import ROOT, Settings
from knowledge_qa.ingestion.chunking import CHUNKING_VERSION, split_sections, structured_sections
from knowledge_qa.ingestion.parsers.documents import parse_document
from knowledge_qa.ingestion.service import ingest
from knowledge_qa.retrieval.embeddings.ollama import EmbeddingClient
from knowledge_qa.storage.vectors.chroma import VectorStore


def reindex(source_name: str, settings: Settings, report_path: Path) -> dict:
    """作用：校验原文并重建新集合，失败保留旧库和进度，可再次运行。
    参数：source_name 为旧集合名；settings 为配置；report_path 为审计输出；返回：迁移结果。
    """
    store = VectorStore(settings)
    if source_name == store.collection_name:
        raise ValueError("来源集合必须与当前目标集合不同")
    source = store.client.get_collection(source_name, embedding_function=None)
    documents = {}
    for metadata in source.get(include=["metadatas"])["metadatas"]:
        documents.setdefault(metadata["document_id"], metadata["filename"])
    if not documents:
        raise ValueError("来源集合没有文档，不重建")
    if not {d.document_id for d in store.documents()} <= documents.keys():
        raise ValueError("目标集合已有来源之外的文档，请先核对，未删除任何数据")
    prepared = []
    for doc_id, filename in documents.items():
        path = settings.raw_data_dir / f"{doc_id}{Path(filename).suffix.lower()}"
        content = path.read_bytes()
        if hashlib.sha256(filename.encode() + b"\0" + content).hexdigest() != doc_id:
            raise ValueError(f"原文与文档ID不匹配：{filename}")
        sections = parse_document(filename, content)
        children = split_sections(sections, settings.chunk_size, settings.chunk_overlap)
        stats = {"document_id": doc_id, "filename": filename, "source_sha256": hashlib.sha256(content).hexdigest(),
                 "planned_chunks": len(children), "articles": sum(s.kind == "article" for s in structured_sections(sections))}
        prepared.append((filename, content, stats))
    report = {"started_at": datetime.now().astimezone().isoformat(), "strategy": CHUNKING_VERSION,
              "source_collection": source_name, "target_collection": store.collection_name,
              "old_chunks": source.count(), "documents": [], "complete": False}
    report_path.parent.mkdir(parents=True, exist_ok=True)
    embedder = EmbeddingClient(settings)
    for filename, content, stats in prepared:
        result = ingest(filename, content, settings, embedder, store)
        report["documents"].append(dict(stats, chunks=result.chunks))
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"{filename}: {result.chunks} children, {stats['articles']} articles", flush=True)
    if {d.document_id for d in store.documents()} != documents.keys():
        raise ValueError("重建后文档ID不完整，未删除旧集合")
    report.update(complete=True, new_chunks=store.collection.count(), finished_at=datetime.now().astimezone().isoformat())
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-collection", required=True)
    args = parser.parse_args()
    report_path = ROOT / "runtime" / f"reindex-{datetime.now().strftime('%Y%m%d-%H%M%S-%f')}.json"
    report = reindex(args.source_collection, Settings(), report_path)
    print(f"REINDEXED {report['old_chunks']} -> {report['new_chunks']}; {report_path}")


if __name__ == "__main__":
    main()
