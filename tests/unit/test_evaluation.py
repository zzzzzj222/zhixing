import pytest

from scripts.evaluate import case_passes


@pytest.mark.parametrize("answer,evidence,filename,passed", [
    ("需要1个工作日。[1]", "审核1个工作日", "制度.docx", True),
    ("时限见原文。[1]", "审核1个工作日", "制度.docx", False),
    ("需要10个工作日。[1]", "审核1个工作日", "制度.docx", False),
    ("需要1个工作日。[1]", "审核10个工作日", "制度.docx", False),
    ("需要1个工作日。[1]", "审核1个工作日", "其他.docx", False),
])
def test_evaluation_requires_exact_number_in_answer_and_source(answer, evidence, filename, passed):
    """作用：回归数字、引用及来源误判；参数：答案、证据、来源名、预期结果。"""
    case = {"answerable": True, "expected_terms": ["1"], "source_filename": "制度.docx"}
    actual = {"answerable": True, "answer": answer, "sources": [{"filename": filename, "text": evidence}]}
    assert case_passes(case, actual) is passed


def test_refusal_cannot_return_sources():
    """作用：拒答不能夹带来源；参数：无。"""
    assert case_passes({"answerable": False}, {"answerable": False, "sources": []})
    assert not case_passes({"answerable": False}, {"answerable": False, "sources": [{"text": "无关资料"}]})
