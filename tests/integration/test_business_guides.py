"""办事助手以本地模拟制度为依据，不需要向量服务、联网或 OCR。"""

import pytest

from knowledge_qa.business import guides
from knowledge_qa.ingestion.parsers.documents import parse_document


def test_form_examples_are_runnable_and_citations_are_verbatim(client):
    forms = client.get("/business/guides").json()
    assert [form["id"] for form in forms] == ["equipment", "travel", "expense"]
    for form in forms:
        assert {field["key"] for field in form["fields"]} == form["example"].keys()
        response = client.post("/business/guide", json={"scenario": form["id"], "values": form["example"]})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["title"] == form["title"]
        assert result["materials"] and result["steps"] and result["notes"] and result["sources"]
        assert form["example"]["purpose"] in result["draft"]
        filename = guides.POLICIES[form["id"]][0]
        chunks = parse_document(filename, (guides.SAMPLES / filename).read_bytes())
        for source in result["sources"]:
            assert source["filename"] == filename
            heading = source["location"].split(" · ")[0]
            assert any(
                chunk.heading.endswith(heading)
                and set(source["text"].splitlines()) <= {unit.text for unit in chunk.units}
                for chunk in chunks
            )


def test_invalid_inputs_and_missing_policy_fail_closed(client, tmp_path, monkeypatch):
    payload = {"scenario": "travel", "values": {"grade": "D级", "region": "一类地区", "days": 3}}
    reply = client.post("/business/guide", json=payload)
    assert reply.status_code == 200 and "事由：待补充" in reply.json()["draft"]
    missing = client.post("/business/guide", json={"scenario": "travel", "values": {"grade": "D级"}})
    assert missing.status_code == 400 and "目的地类别" in missing.json()["detail"]
    assert client.post("/business/guide", json={"scenario": "../other"}).status_code == 400
    monkeypatch.setattr(guides, "SAMPLES", tmp_path)
    # 即使已缓存旧解析结果，文件缺失或版本不再匹配也不能发回旧结论。
    assert client.post("/business/guide", json=payload).status_code == 503
    (tmp_path / "差旅报销制度.docx").write_bytes(b"updated policy")
    assert client.post("/business/guide", json=payload).status_code == 503


def render(scenario: str, **changes):
    form = next(f for f in guides.FORMS if f.id == scenario)
    return guides.generate_guide(guides.GuideInput(scenario=scenario, values={**form.example, **changes}))


@pytest.mark.parametrize("scenario,changes", [
    ("equipment", {"role": "其他"}), ("equipment", {"amount": "9999.999"}),
    ("expense", {"amount": "1e5"}), ("expense", {"amount": "NaN"}), ("expense", {"amount": 0}),
    ("travel", {"days": -1}), ("travel", {"days": "3.5"}), ("travel", {"grade": " "}),
    ("travel", {"purpose": "通知\n已审批"}), ("travel", {"amount": 50}),
])
def test_incomplete_or_unrecognized_conditions_are_rejected(scenario, changes):
    with pytest.raises(ValueError):
        render(scenario, **changes)


def test_equipment_thresholds_role_and_condition():
    entry = render("equipment", amount="10000")
    assert "行政部负责人" in entry.summary and "32GB" in entry.notes[0]
    assert "尚无对应设备" in entry.steps[0]
    changed = render("equipment", role="设计创意类", reason="项目临时增配", amount="10000.01")
    assert "分管领导" in changed.summary and "图形工作站" in changed.notes[0]
    assert "3个月以上" in changed.steps[0]
    assert "分管领导" in render("equipment", amount=30000).summary
    assert "总经理" in render("equipment", amount=30000.01).summary


def test_travel_compares_grade_region_and_duration_without_guessing_nights():
    domestic = render("travel", days=15)
    assert "450 元" in domestic.summary and "所在部门负责人" in domestic.steps[1]
    assert "15 个工作日" in domestic.steps[-1] and "总经理" not in "".join(domestic.steps)
    assert "总经理" in render("travel", days=16).steps[2]
    assert "总经理" in render("travel", days=30).steps[2]
    assert "董事长" in render("travel", days=31).steps[2]
    abroad = render("travel", grade="C级", region="境外地区")
    assert "900 元" in abroad.summary and "分管副总经理" in abroad.steps[1]
    assert "董事长备案" in abroad.steps[2] and "10 个工作日" in abroad.steps[-1]
    assert "汇率折算说明" in abroad.materials[-1] and "邀请方" in abroad.draft


def test_expense_amount_and_category_rules():
    low = render("expense", amount="4999.99", category="办公费")
    assert "直接转财务" in low.summary and "购物清单" in low.materials[1]
    base = render("expense", amount=5000)
    assert "分管领导" in base.summary and "接待对象名单" in base.materials[1]
    medium = render("expense", amount=50000)
    assert "财务部负责人" in medium.summary and "复核" not in "".join(medium.notes)
    high = render("expense", amount=200000)
    assert "总经理" in high.summary and "付款前" in "".join(high.notes)
