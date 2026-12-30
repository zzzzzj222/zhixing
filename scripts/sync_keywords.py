"""将现有 Chroma 文本块同步到 OpenSearch，不调用模型，不改写原文与向量。"""

import argparse

from knowledge_qa.core.settings import Settings
from knowledge_qa.retrieval.opensearch import KeywordSearchError
from knowledge_qa.storage.vectors.chroma import VectorStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--force", action="store_true", help="强制重建派生关键词索引")
    args = parser.parse_args()
    settings = Settings()
    store = VectorStore(settings)
    try:
        store.sync_keywords(force=args.force)
    except KeywordSearchError as exc:
        parser.exit(1, f"{exc}\n")
    print(f"SYNCED {store.collection_name}: {store.collection.count()} chunks")


if __name__ == "__main__":
    main()
