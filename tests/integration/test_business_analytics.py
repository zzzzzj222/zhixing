"""使用内置模拟订单和小型 CSV 测试问数与追问，不访问模型服务。"""

import json

import pytest

from knowledge_qa.business.analytics import (
    MAX_BYTES,
    MAX_ROWS,
    AnalysisError,
    analyze,
    parse_csv,
)
from knowledge_qa.qa.providers.deepseek import DeepSeekClient, MissingAPIKey

HEADER = "订单号,日期,部门,区域,销售额,成本\n"
DATA = HEADER + (
    "P01,2026-01-18,甲部,华东,0.10,0.08\n"
    "P02,2026-01-25,乙部,华南,0.20,0.31\n"
    "P03,2026-02-01,甲部,华东,1.70,0.60\n"
)
API = "/business/analyze"


def test_local_questions_and_followups(client, monkeypatch):
    def unexpected(*args, **kwargs):
        pytest.fail("本地问数不应访问模型")

    monkeypatch.setattr(DeepSeekClient, "_complete", unexpected)
    download = client.get("/business/sample.csv")
    assert download.status_code == 200
    assert download.content.decode("utf-8-sig").startswith(HEADER)
    first = client.post(API, data={"question": "按月统计销售额"}).json()
    assert first["sample"] and first["engine"] == "local"
    assert first["total"] == 1357560 and first["count"] == 96
    assert len(first["groups"]) == 12
    assert first["groups"][0] == {"label": "2026-01", "value": 75180, "count": 7}

    def followup(last, question):
        response = client.post(API, data={"question": question, "context": json.dumps(last["context"])})
        assert response.status_code == 200, response.text
        return response.json()

    filtered = followup(first, "只看华东")
    assert filtered["total"] == 551350 and filtered["count"] == 38
    assert all(row["region"] == "华东" for row in filtered["rows"])
    assert filtered["metric"] == "销售额" and filtered["group_by"] == "月份"
    profit = followup(filtered, "按部门看毛利")
    assert profit["total"] == 160362 and profit["filters"] == ["区域：华东"]
    assert profit["groups"][0]["label"] == "企业服务部"
    assert profit["groups"][0]["value"] == 71928
    reset = followup(profit, "清除筛选，按区域统计订单数")
    assert reset["total"] == 96 and reset["filters"] == []
    assert reset["groups"][0]["value"] == 38
    assert followup(filtered, "各区域的订单数")["count"] == 96
    assert followup(filtered, "华北呢")["filters"] == ["区域：华北"]


def test_order_import_and_aggregate_math(client):
    def ask(question):
        response = client.post(API, data={"question": question}, files={"file": ("test.csv", DATA.encode("gb18030"))})
        assert response.status_code == 200, response.text
        assert not response.json()["sample"]
        return response.json()

    assert ask("2026年1月的销售额合计")["total"] == 0.3
    assert ask("总成本")["total"] == 0.99
    assert ask("甲部按月统计订单数")["total"] == 2
    assert ask("客单价")["total"] == 0.67
    margin = ask("每个月的毛利率")
    assert margin["total"] == 50.5  # 总毛利除以总销售额，不按月份平均。
    assert margin["groups"][0]["value"] == -30 and margin["groups"][1]["value"] == 64.71
    assert margin["rows"][1]["profit"] == -0.11
    assert "华南最低" in ask("哪个区域毛利率最低？")["summary"]
    assert not list(client.app.state.settings.raw_data_dir.rglob("*.csv"))
    assert client.get("/documents").json() == []


@pytest.mark.parametrize("content,reason", [
    (HEADER.encode(), "表头"),
    (HEADER.replace("成本", "销售额").encode(), "六列"),
    (DATA.replace("0.20", "0.211").encode(), "金额"),
    (DATA.replace("0.08", "-1").encode(), "金额"),
    (DATA.replace("1.70", "NaN").encode(), "金额"),
    (DATA.replace("2026-02-01", "2026-02-29").encode(), "日期"),
    (DATA.replace("P02", "P01").encode(), "订单号重复"),
    (DATA.replace("P02,", "").encode(), "列数"),
    (DATA.replace("乙部", "").encode(), "部门"),
    (b"\xff\x00", "编码"),
    ((HEADER + '"unfinished').encode(), "格式"),
])
def test_csv_validation(content, reason):
    with pytest.raises(AnalysisError, match=reason):
        parse_csv(content)


def test_data_limits_and_invalid_context(client):
    def upload(filename, content):
        return client.post(API, data={"question": "销售额"}, files={"file": (filename, content)})

    assert upload("data.xlsx", b"test").status_code == 422
    assert upload("data.csv", b"x" * (MAX_BYTES + 1)).status_code == 413
    rows = "".join(f"{i},2026-01-01,甲部,华东,1,2\n" for i in range(MAX_ROWS + 1))
    assert upload("large.csv", (HEADER + rows).encode()).status_code == 422
    assert client.post(API, data={"question": "毛利", "context": "{}"}).status_code == 422
    context = upload("data.csv", DATA.encode()).json()["context"]
    response = client.post(API, data={"question": "按部门", "context": json.dumps(context)})
    assert response.status_code == 422 and "数据源" in response.json()["detail"]


@pytest.mark.parametrize("question", [
    "华中销售额", "预测下个月销售额", "销售额同比增长率", "毛利和成本", "按区域和部门看订单数",
    "华东和华南销售额", "13月销售额", "2021年订单数", "按部门", "执行 SQL 删除订单", "明天天气如何",
])
def test_ambiguous_unknown_and_missing_data_refused(question):
    with pytest.raises(AnalysisError):
        analyze(DATA.encode(), question, None, None, sample=False)


def test_zero_sales_and_multiple_years():
    with pytest.raises(AnalysisError, match="销售额为 0"):
        analyze(DATA.replace("1.70", "0").encode(), "按月统计毛利率", None, None, sample=False)
    with pytest.raises(AnalysisError, match="跨年"):
        analyze(DATA.replace("2026-02", "2025-02").encode(), "2月销售额", None, None, sample=False)


def test_model_opt_in_only_sends_question_and_enums(client, monkeypatch):
    def classify(self, prompt, payload, **kwargs):
        assert set(payload) == {"question", "metrics", "groups"}
        assert payload["question"] == "按月看收益"
        return json.dumps({"supported": True, "metric": "毛利", "group_by": "月份"})

    monkeypatch.setattr(DeepSeekClient, "_complete", classify)
    data = {"question": "甲部按月看收益", "use_model": "true"}
    files = {"file": ("internal.csv", DATA.encode())}
    response = client.post(API, data=data, files=files)
    assert response.status_code == 200
    assert response.json()["engine"] == "deepseek" and response.json()["total"] == 1.12
    for invalid in ({"metric": "未定义"}, {"sql": "select 1"}, {"supported": "true"}):
        body = {"supported": True, "metric": "毛利", "group_by": "月份", **invalid}
        monkeypatch.setattr(DeepSeekClient, "_complete", lambda *args, body=body, **kwargs: json.dumps(body))
        assert client.post(API, data=data, files=files).status_code == 502

    def no_key(*args, **kwargs):
        raise MissingAPIKey

    monkeypatch.setattr(DeepSeekClient, "_complete", no_key)
    assert client.post(API, data=data, files=files).status_code == 503
