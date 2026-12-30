from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from knowledge_qa.core.settings import Settings
from knowledge_qa.qa.providers.deepseek import DeepSeekClient, RetrievalPlan
from knowledge_qa.retrieval.service import retrieve, select_sources
from knowledge_qa.schemas.rag import Source


def source(chunk_id):
    return Source(citation=99, chunk_id=chunk_id, document_id=chunk_id,
                  filename=f"{chunk_id}.txt", location="全文", text=f"条款{chunk_id}", similarity=0.8)


@pytest.fixture
def model():
    model = Mock(spec=DeepSeekClient)
    model.plan_retrieval.return_value = RetrievalPlan(queries=["甲？", "乙？"])
    return model


@pytest.fixture
def reranker():
    ranker = Mock()
    ranker.rank.side_effect = lambda question, sources: sources
    return ranker


@pytest.fixture
def keywords():
    index = Mock()
    index.search.return_value = []
    return index


def make_store(groups, count=4, keywords=None):
    return SimpleNamespace(collection=SimpleNamespace(count=lambda: count),
                           search_keywords=keywords.search if keywords else Mock(return_value=[]),
                           search=Mock(side_effect=groups),
                           expand_parents=lambda sources, **kwargs: sources)


@pytest.mark.parametrize("planned,expected", [
    (["材料要求", "材料要求"], ["材料要求", "出差后多久提交报销以及准备什么材料"]),
    (["出差后多久提交报销以及准备什么材料"], ["出差后多久提交报销以及准备什么材料"]),
    (["甲", "乙", "丙", "丁", "戊"], ["甲", "乙", "丙", "丁", "戊", "出差后多久提交报销以及准备什么材料"]),
])
def test_model_queries_are_used_without_punctuation_rules_and_keep_original(model, reranker, planned, expected):
    question = "出差后多久提交报销以及准备什么材料"
    model.plan_retrieval.return_value = RetrievalPlan(queries=planned)
    embedder = Mock()
    embedder.embed.return_value = [[1]] * len(expected)
    store = make_store([[]] * len(expected), count=1)
    assert retrieve(question, 5, Settings(_env_file=None, retrieval_mode="hybrid"), embedder, store, model, reranker) == []
    model.plan_retrieval.assert_called_once_with(question)
    embedder.embed.assert_called_once_with(expected, query=True)
    assert store.search.call_count == len(expected)
    reranker.rank.assert_not_called()


def test_rrf_fuses_duplicate_chunks_then_reranks_before_budget_and_renumbers(model, reranker):
    a, b, c, d = [source(name) for name in "abcd"]
    embedder = Mock()
    embedder.embed.return_value = [[1], [2], [3]]
    store = make_store([[a, b], [c, a], [a, d]])
    settings = Settings(_env_file=None, retrieval_mode="hybrid")
    model.plan_retrieval.return_value = RetrievalPlan(queries=["退票费能报吗？", "能转入朋友账户吗？"])
    reranker.rank.side_effect = lambda question, sources: list(reversed(sources))
    result = retrieve("退票费能报吗？能转入朋友账户吗？", 4, settings, embedder, store, model, reranker)
    pool = reranker.rank.call_args.args[1]
    assert pool[0].chunk_id == "a"
    assert all(len({s.chunk_id for s in call.args[1]}) == 2 for call in reranker.rank.call_args_list)
    assert [call.args[0] for call in reranker.rank.call_args_list] == ["退票费能报吗？", "能转入朋友账户吗？", "退票费能报吗？能转入朋友账户吗？"]
    assert [s.chunk_id for s in result] == ["b", "a", "d", "c"]
    assert [s.citation for s in result] == [1, 2, 3, 4]
    assert all(s.citation == 99 for s in [a, b, c, d])
    embedder.embed.assert_called_once_with(
        ["退票费能报吗？", "能转入朋友账户吗？", "退票费能报吗？能转入朋友账户吗？"], query=True)
    assert all(call.args[1:] == (settings.retrieval_candidate_k, settings.min_similarity)
               for call in store.search.call_args_list)


@pytest.mark.parametrize("question,top_k", [("报销多久到账？", 5), ("退票费能报吗？能转朋友账户吗？", 1)])
def test_single_query_and_one_source_budget_still_use_hybrid_and_reranker(model, reranker, keywords, question, top_k):
    model.plan_retrieval.return_value = RetrievalPlan(queries=[question])
    embedder = Mock()
    embedder.embed.return_value = [[1]]
    store = make_store([[source("a")]], count=1, keywords=keywords)
    result = retrieve(question, top_k, Settings(_env_file=None, retrieval_mode="hybrid"), embedder, store, model, reranker)
    assert [s.chunk_id for s in result] == ["a"]
    assert result[0].citation == 1
    keywords.search.assert_called_once()
    reranker.rank.assert_called_once()
    embedder.embed.assert_called_once_with([question], query=True)
    if top_k == 1:
        model.plan_retrieval.assert_not_called()
    else:
        model.plan_retrieval.assert_called_once_with(question)


def test_empty_store_does_not_embed_plan_or_rerank(model, reranker, keywords):
    embedder = Mock()
    store = SimpleNamespace(collection=SimpleNamespace(count=lambda: 0))
    assert retrieve("甲？乙？", 5, Settings(_env_file=None, retrieval_mode="hybrid"), embedder, store, model, reranker) == []
    embedder.embed.assert_not_called()
    model.plan_retrieval.assert_not_called()
    keywords.search.assert_not_called()
    reranker.rank.assert_not_called()


def test_keyword_search_recovers_dense_miss_and_reranker_selects_before_final_budget(model, reranker, keywords):
    embedder = Mock()
    embedder.embed.return_value = [[1], [2], [3]]
    store = make_store([[], [source("a"), source("b")], []], count=3, keywords=keywords)
    lexical = source("c").model_copy(update={"similarity": None})
    keywords.search.side_effect = [[lexical], [source("a")], []]
    reranker.rank.side_effect = lambda question, sources: sorted(sources, key=lambda s: s.chunk_id == "c", reverse=True)
    result = retrieve("甲？乙？", 2, Settings(_env_file=None, retrieval_mode="hybrid"), embedder, store, model, reranker)
    assert [s.chunk_id for s in result] == ["c", "a"]
    assert result[0].similarity is None
    assert [len(call.args[1]) for call in reranker.rank.call_args_list] == [1, 2]
    assert [s.citation for s in result] == [1, 2]


def test_embedding_failure_still_propagates_for_api_error_handling(model, reranker):
    embedder = Mock()
    embedder.embed.side_effect = httpx.ConnectError("unavailable")
    store = SimpleNamespace(collection=SimpleNamespace(count=lambda: 1), search=Mock())
    with pytest.raises(httpx.ConnectError):
        retrieve("甲？乙？", 5, Settings(_env_file=None, retrieval_mode="hybrid"), embedder, store, model, reranker)
    store.search.assert_not_called()


def test_scoped_retrieval_preserves_each_document_after_reranking(model, reranker, keywords):
    embedder = Mock()
    embedder.embed.return_value = [[1], [2], [3]]
    a2 = source("a2").model_copy(update={"document_id": "a"})
    store = make_store([[source("a"), a2], [source("b")], [], [], [], []], keywords=keywords)
    reranker.rank.side_effect = lambda question, sources: sorted(sources, key=lambda s: s.document_id == "a", reverse=True)
    result = retrieve("时限多少？材料是什么？", 2, Settings(_env_file=None, retrieval_mode="hybrid"), embedder, store, model, reranker,
                      document_ids=["a", "b"])
    assert [s.document_id for s in result] == ["a", "b"]
    assert [call.kwargs["document_ids"] for call in store.search.call_args_list] == [["a"], ["b"]] * 3
    assert [call.kwargs["document_ids"] for call in keywords.search.call_args_list] == [["a"], ["b"]] * 3


def test_candidate_pool_reserves_each_selected_document_before_reranking():
    ranked = [source(str(i)).model_copy(update={"document_id": "a"}) for i in range(25)] + [source("b")]
    selected = select_sources(ranked, 20, ["a", "b"])
    assert len(selected) == 20
    assert {s.document_id for s in selected} == {"a", "b"}


def test_rrf_promotes_cross_branch_match_without_adding_raw_scores(model, reranker, keywords):
    model.plan_retrieval.return_value = RetrievalPlan(queries=["外借"])
    embedder = Mock()
    embedder.embed.return_value = [[1]]
    a = source("a").model_copy(update={"similarity": 0.99})
    b = source("b").model_copy(update={"similarity": 0.49})
    keywords.search.return_value = [b.model_copy(update={"similarity": None}), source("c")]
    result = retrieve("外借", 2, Settings(_env_file=None, retrieval_mode="hybrid"), embedder, make_store([[a, b]], keywords=keywords), model, reranker)
    assert [s.chunk_id for s in result] == ["b", "a"]
    assert result[0].similarity == 0.49
    assert len(reranker.rank.call_args.args[1]) == 3


def test_reranker_failure_propagates_without_falling_back(model, reranker):
    model.plan_retrieval.return_value = RetrievalPlan(queries=["时限"])
    embedder = Mock()
    embedder.embed.return_value = [[1]]
    reranker.rank.side_effect = ValueError("model unavailable")
    with pytest.raises(ValueError, match="unavailable"):
        retrieve("时限", 5, Settings(_env_file=None, retrieval_mode="hybrid"), embedder, make_store([[source("a")]]), model, reranker)
