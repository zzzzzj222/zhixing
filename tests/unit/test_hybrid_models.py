from unittest.mock import Mock
from types import SimpleNamespace

import numpy as np
import pytest

from knowledge_qa.core.settings import Settings
from knowledge_qa.retrieval.opensearch import tokenize
from knowledge_qa.retrieval.reranking import Reranker
from knowledge_qa.schemas.rag import Source


def source(chunk_id, text, document_id="d"):
    return Source(citation=1, chunk_id=chunk_id, document_id=document_id, filename="规程.txt",
                  location="正文", text=text, similarity=None)


def test_chinese_tokenization_preserves_identifiers_and_ignores_punctuation():
    assert "设备" in tokenize("设备外借")
    assert "zx901" in tokenize("编号 ZX901")
    assert tokenize("？！ ") == []


def test_reranker_uses_original_sources_and_separate_scores(monkeypatch):
    from knowledge_qa.retrieval import reranking

    backend = Mock()
    backend.run.return_value = [np.array([[-1.0], [2.0]])]
    factory = Mock(return_value=backend)
    monkeypatch.setattr(reranking.ort, "InferenceSession", factory)
    download = Mock(return_value="cached-tokenizer.json")
    monkeypatch.setattr(reranking, "hf_hub_download", download)
    tokenizer = Mock()
    tokenizer.get_vocab_size.return_value = 250002
    tokenizer.encode_batch.side_effect = lambda pairs: [SimpleNamespace(ids=[0, 3, 2], attention_mask=[1, 1, 1]) for _ in pairs]
    monkeypatch.setattr(reranking, "Tokenizer", Mock(from_file=Mock(return_value=tokenizer)))
    ranker = Reranker(Settings(_env_file=None))
    assert ranker.rank("外借", []) == []
    factory.assert_not_called()
    blocks = [source("a", "原文甲"), source("b", "原文乙")]
    result = ranker.rank("外借", blocks)
    assert [s.chunk_id for s in result] == ["b", "a"]
    assert [s.text for s in result] == ["原文乙", "原文甲"]
    np.testing.assert_allclose([s.rerank_score for s in result], [0.8807970779, 0.2689414214])
    assert all(s.similarity is None for s in result)
    assert all(s.rerank_score is None for s in blocks)
    ranker.rank("外借", blocks)
    factory.assert_called_once()
    assert ranker._tokenizer is tokenizer
    tokenizer.enable_truncation.assert_called_once_with(max_length=512, stride=64)
    assert download.call_count == 2
    assert {call.kwargs["filename"] for call in download.call_args_list} == {"onnx/model_quantized.onnx", "tokenizer.json"}
    tokenizer.encode_batch.assert_called_with([("外借", "原文甲"), ("外借", "原文乙")])
    assert backend.run.call_args.args[1]["input_ids"].dtype == np.int64


@pytest.mark.parametrize("result", [
    [], [[0.2]], [[0.2, 0.9], [0.3, 0.8]], [[float("nan")], [0.9]], [[0.2], [float("inf")]],
])
def test_reranker_rejects_wrong_shape_or_invalid_logits(result):
    ranker = Reranker(Settings(_env_file=None))
    ranker._session = Mock()
    ranker._session.run.return_value = [np.array(result)]
    ranker._tokenizer = Mock()
    ranker._tokenizer.encode_batch.return_value = [SimpleNamespace(ids=[0], attention_mask=[1])] * 2
    with pytest.raises(ValueError, match="Reranker"):
        ranker.rank("外借", [source("a", "甲"), source("b", "乙")])


def test_reranker_wraps_backend_failure():
    ranker = Reranker(Settings(_env_file=None))
    ranker._session = Mock()
    ranker._session.run.side_effect = RuntimeError("broken ONNX")
    ranker._tokenizer = Mock()
    ranker._tokenizer.encode_batch.return_value = [SimpleNamespace(ids=[0], attention_mask=[1])]
    with pytest.raises(ValueError, match="Reranker"):
        ranker.rank("外借", [source("a", "甲")])


def test_mismatched_tokenizer_fails_without_caching_bad_ranker(monkeypatch):
    from knowledge_qa.retrieval import reranking

    monkeypatch.setattr(reranking.ort, "InferenceSession", Mock())
    monkeypatch.setattr(reranking, "hf_hub_download", Mock(return_value="cached.json"))
    tokenizer = Mock()
    tokenizer.get_vocab_size.return_value = 30522
    monkeypatch.setattr(reranking, "Tokenizer", Mock(from_file=Mock(return_value=tokenizer)))
    ranker = Reranker(Settings(_env_file=None))
    with pytest.raises(ValueError, match="Reranker"):
        ranker.rank("外借", [source("a", "甲")])
    assert ranker._session is None


def test_candidate_budget_and_cache_path_validation():
    from knowledge_qa.core.settings import ROOT

    settings = Settings(_env_file=None, reranker_cache_dir="runtime/test-model")
    assert settings.reranker_cache_dir == ROOT / "runtime/test-model"
    with pytest.raises(ValueError):
        Settings(_env_file=None, retrieval_candidate_k=7)


def test_reranker_scores_overflow_windows_so_tail_evidence_is_not_discarded():
    ranker = Reranker(Settings(_env_file=None))
    window = lambda token: SimpleNamespace(ids=[token], attention_mask=[1], overflowing=[])
    first = window(1)
    first.overflowing = [window(2)]
    ranker._tokenizer = Mock()
    ranker._tokenizer.encode_batch.return_value = [first, window(3)]
    ranker._session = Mock()
    ranker._session.run.return_value = [np.array([[-3.0], [4.0], [1.0]])]
    result = ranker.rank("尾部条件", [source("a", "长段落，尾部包含条件"), source("b", "其他")])
    assert [s.chunk_id for s in result] == ["a", "b"]
    assert ranker._session.run.call_args.args[1]["input_ids"].tolist() == [[1], [2], [3]]
