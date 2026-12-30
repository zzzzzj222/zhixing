"""不依赖模型的中文检索。词频向量仅作候选，精确词项匹配消除哈希碰撞。"""

import re
import unicodedata
from collections import Counter, defaultdict
from collections.abc import Iterator
from math import log1p
from zlib import crc32

from knowledge_qa.schemas.rag import Source

ENCODER = "cjk-bigram-v1"
_WORD = re.compile(r"[\u3400-\u9fff]+|[a-z0-9]+|[^\W_]", re.UNICODE)


def tokens(text: str) -> Iterator[str]:
    """连续汉字滑窗取相邻两字，英文与数字保留为完整编号。"""
    for match in _WORD.finditer(unicodedata.normalize("NFKC", text).casefold()):
        word = match.group()
        if len(word) > 1 and "\u3400" <= word[0] <= "\u9fff":
            for start in range(len(word) - 1):
                yield word[start:start + 2]
        else:
            yield word


def vector(text: str) -> list[float]:
    """固定维度和稳定散列避免跨进程变化；不加载权重或访问网络。"""
    values = [0.0] * 1024
    for word, frequency in Counter(tokens(text)).items():
        values[crc32(word.encode()) % len(values)] += log1p(frequency)
    return values


def matching_sources(question: str, sources: list[Source]) -> list[Source]:
    """保留 RRF 排序，剔除只有向量碰撞却没有实际词项重叠的候选。"""
    terms = set(tokens(question))
    return [s for s in sources if not terms.isdisjoint(tokens(f"{s.filename}\n{s.location}\n{s.text}"))]


class BM25Index:
    """每个 Chroma 集合按版本惰性重建。原始文档及向量仍由 Chroma 提供。"""

    def __init__(self, revision: str, sources: list[Source]):
        self.revision = revision
        self.sources = sources
        self.postings = defaultdict(list)
        self.lengths = []
        for index, source in enumerate(sources):
            counts = Counter(tokens(f"{source.filename}\n{source.location}\n{source.text}"))
            self.lengths.append(counts.total())
            for term, frequency in counts.items():
                self.postings[term].append((index, frequency))
        self.average = sum(self.lengths) / max(len(sources), 1) or 1

    def search(self, question: str, top_k: int, *, document_ids: list[str] | None = None) -> list[Source]:
        scores = defaultdict(float)
        k1, b = 1.2, 0.75
        for term in dict.fromkeys(tokens(question)):
            hits = self.postings.get(term, ())
            idf = log1p((len(self.sources) - len(hits) + 0.5) / (len(hits) + 0.5))
            for index, frequency in hits:
                if document_ids is not None and self.sources[index].document_id not in document_ids:
                    continue
                normalization = k1 * (1 - b + b * self.lengths[index] / self.average)
                scores[index] += idf * frequency * (k1 + 1) / (frequency + normalization)
        ranked = sorted(scores, key=scores.get, reverse=True)
        return [self.sources[i] for i in ranked[:top_k]]
