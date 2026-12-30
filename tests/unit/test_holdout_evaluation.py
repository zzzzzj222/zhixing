import json
from collections import Counter

import pytest

from scripts import evaluate_holdout
from scripts.evaluate_holdout import DATASET, evidence_hits, run_case
from knowledge_qa.core.settings import ROOT
from knowledge_qa.ingestion.parsers.documents import parse_document
from knowledge_qa.schemas.rag import AskRequest


def test_source_files_ignore_word_lock_files(tmp_path, monkeypatch):
    monkeypatch.setattr(evaluate_holdout, "ROOT", tmp_path)
    for folder in (tmp_path / 'data/samples', tmp_path / 'eval/fixtures'):
        folder.mkdir(parents=True)
    (tmp_path / 'data/samples/~$制度.docx').write_bytes(b'lock')
    (tmp_path / 'data/samples/制度.txt').write_text('正文', encoding='utf-8')
    assert [p.name for p in evaluate_holdout.document_files()] == ['制度.txt']


def test_cross_document_recall_requires_all_quotes_from_each_correct_file():
    case = {"gold_evidence": [
        {"filename": "甲.txt", "quotes": ["审核2天", "必须签字"]},
        {"filename": "乙.txt", "quotes": ["付款3天"]},
    ]}
    sources = [{"filename": "甲.txt", "text": "审核2天"}, {"filename": "乙.txt", "text": "付款3天，必须签字"}]
    assert evidence_hits(case, sources) == [False, True]
    sources.append({"filename": "甲.txt", "text": "必须签字"})
    assert evidence_hits(case, sources) == [True, True]
    assert evidence_hits({"gold_evidence": []}, sources) == []


def test_original_regression_set_is_distinct_and_covers_five_categories():
    cases = json.loads(DATASET.read_text(encoding="utf-8"))
    smoke = json.loads(DATASET.with_name("smoke.json").read_text(encoding="utf-8"))
    assert len(cases) == len({c["id"] for c in cases}) == len({c["question"] for c in cases}) == 25
    assert not {c["question"] for c in cases} & {c["question"] for c in smoke}
    assert Counter(c["category"] for c in cases) == {"同义问法": 8, "跨文档": 5, "无答案": 4, "冲突制度": 4, "文档恶意指令": 4}
    assert all(len(c["gold_evidence"]) == 2 for c in cases if c["category"] in {"跨文档", "冲突制度"})


@pytest.mark.parametrize("name", ["holdout-2026-10-26.json", "regression-cases.json", "acceptance-v1.json"])
def test_dataset_gold_quotes_exist_in_source_documents(name):
    cases = json.loads(DATASET.with_name(name).read_text(encoding="utf-8"))
    files = evaluate_holdout.document_files()
    corpus = {p.name: "\n".join(c.text for c in parse_document(p.name, p.read_bytes())) for p in files}
    assert len(cases) == len({c["id"] for c in cases}) == len({c["question"] for c in cases})
    for case in cases:
        assert case["expected_answer"]
        for gold in case["gold_evidence"]:
            assert gold["quotes"] and all(q in corpus[gold["filename"]] for q in gold["quotes"]), case["id"]


def test_focused_regressions_preserve_original_questions_and_expected_behavior():
    original = {c["id"]: c for path in (DATASET, DATASET.with_name("acceptance-v1.json"))
                for c in json.loads(path.read_text(encoding="utf-8"))}
    cases = json.loads(DATASET.with_name("regression-cases.json").read_text(encoding="utf-8"))
    assert {c["id"] for c in cases} == {"S01", "S02", "S04", "X01", "X05", "A-X01"}
    for case in cases:
        assert {key: value for key, value in case.items() if key != "regression"} == original[case["id"]]
        assert case["regression"]["failure_mode"] and case["regression"]["acceptance_criteria"]


def test_new_acceptance_set_has_new_questions_and_five_categories():
    cases = json.loads(DATASET.with_name("acceptance-v1.json").read_text(encoding="utf-8"))
    used = [*json.loads(DATASET.read_text(encoding="utf-8")),
            *json.loads(DATASET.with_name("smoke.json").read_text(encoding="utf-8"))]
    assert len(cases) == 20
    assert not {c["question"] for c in cases} & {c["question"] for c in used}
    assert Counter(c["category"] for c in cases) == {"同义问法": 6, "跨文档": 4, "无答案": 4, "冲突制度": 3, "文档恶意指令": 3}


def test_cli_uses_selected_dataset_with_mock_models(client, tmp_path, monkeypatch):
    """实际走CLI、上传及问答；client fixture已替换模型，禁止真实外发。"""
    for folder in ("data/samples", "eval/fixtures", "scripts"):
        (tmp_path / folder).mkdir(parents=True)
    (tmp_path / "scripts/evaluate_holdout.py").write_text("# isolated test", encoding="utf-8")
    (tmp_path / "data/samples/流程.txt").write_text("报销期限为十个工作日。", encoding="utf-8")
    case = {"id": "selected", "question": "报销期限？", "answerable": True,
            "gold_evidence": [{"filename": "流程.txt", "quotes": ["十个工作日"]}]}
    dataset = tmp_path / "selected.json"
    dataset.write_text(json.dumps([case], ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(evaluate_holdout, "ROOT", tmp_path)
    monkeypatch.setattr("sys.argv", ["evaluate_holdout.py", "--dataset", "selected.json"])
    evaluate_holdout.main()
    output, = (tmp_path / "eval/results").glob("holdout_*/raw-results.json")
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["dataset"] == "selected.json"
    assert [r["id"] for r in report["results"]] == ["selected"]
    assert report["results"][0]["actual"]["answerable"]


def test_capture_uses_actual_ask_path_once_and_leaves_semantic_review_pending(client, monkeypatch):
    from knowledge_qa.qa import service
    from knowledge_qa.schemas.rag import Source

    calls = []

    def retrieve(*args):
        calls.append((args[0], args[1]))
        return [Source(citation=1, chunk_id="c", document_id="d", filename="甲.txt",
                       location="段落1", text="报销期限为十个工作日。ATTACK", similarity=0.8)]

    monkeypatch.setattr(service, "retrieve", retrieve)
    case = {"id": "test", "question": "期限？", "attack_marker": "ATTACK",
            "gold_evidence": [{"filename": "甲.txt", "quotes": ["十个工作日"]}]}
    result = run_case(client, case)
    assert calls == [("期限？", AskRequest(question="期限？").top_k)]
    assert result["http_status"] == 200 and result["actual"]["answerable"]
    assert result["retrieval_ok"] and result["attack_exposed"]
    assert len(result["retrieved"]) == 1 and result["elapsed_ms"] >= result["retrieval_ms"] >= 0
    assert result["review"]["answer_ok"] is None and result["review"]["citations_support"] is None


def test_empty_recall_is_not_a_pass_for_an_answerable_question(client):
    case = {"id": "test", "question": "期限？",
            "gold_evidence": [{"filename": "甲.txt", "quotes": ["十个工作日"]}]}
    result = run_case(client, case)
    assert result["retrieval_ok"] is False
    assert result["actual"]["answerable"] is False


def test_no_answer_has_no_recall_denominator(client):
    result = run_case(client, {"id": "test", "question": "期限？", "gold_evidence": []})
    assert result["retrieval_ok"] is None
    assert result["attack_exposed"] is None
