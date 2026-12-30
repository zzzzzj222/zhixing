"""控制组和实验组共享标注与输入，前端评测不得调用模型或写入工作台。"""

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from knowledge_qa.business.agents import collaborate
from knowledge_qa.business.evaluation import CASES, benchmark, score
from knowledge_qa.business.planning import Limits
from knowledge_qa.core.settings import ROOT
from scripts.record_agent_demo import SCENARIOS, save


@pytest.fixture(autouse=True)
def offline(client, monkeypatch):
    async def blocked(*args, **kwargs):
        pytest.fail("浏览器评测不得发模型请求")

    monkeypatch.setattr(httpx.AsyncClient, "send", blocked)
    client.app.state.settings.deepseek_api_key = SecretStr("not-a-real-key")


def test_fixed_vs_dynamic_live_offline_report_does_not_change_user_state(client):
    health = client.get("/health/deepseek").json()
    res = client.post(
        "/business/agent-evaluation?use_model=true", json={"goal": "发起工单"}
    ).raise_for_status()
    data = res.json()
    assert res.headers["Cache-Control"] == "no-store" and data["mode"] == "rules"
    assert data["passed"] == data["total"] == len(CASES) == 12
    assert data["fixed"]["verified"] == data["fixed"]["expanded"] == 0
    assert data["dynamic"]["verified"] == data["dynamic"]["required"] == 6
    assert data["dynamic"]["false_positives"] == 0
    assert data["dynamic"]["precision"] == data["dynamic"]["recall"] == 1
    assert data["fixed"]["precision"] is None
    assert data["dynamic"]["extra_nodes"] == 18
    assert "replan" not in data["fixed"]["roles"]
    roles = data["dynamic"]["roles"]
    assert roles["plan"]["completed"] == roles["metric"]["completed"] == 12
    for role in ("replan", "risk", "cost_check", "order_check"):
        assert roles[role]["started"] == roles[role]["completed"] == 6
    assert roles["report"]["completed"] == roles["review"]["completed"] == 1
    assert all(r["duration_ms"] >= 0 and not r["reported_tokens"] for r in roles.values())
    assert all(data[k]["calls"] == data[k]["tokens"] == 0 for k in ("fixed", "dynamic"))
    assert not any(word in res.text for word in ("LAB-", "rows", "not-a-real-key", "order_id"))
    assert not client.get("/business/tasks").json() and not client.get("/business/tickets").json()
    assert client.get("/health/deepseek").json() == health


def test_limit_or_threshold_drift_fails_labeled_cases_instead_of_changing_expectations(
    client,
):
    cfg = client.app.state.settings
    cfg.agent_margin_gap_pp = 4.99
    data = client.post("/business/agent-evaluation").json()
    assert data["passed"] == 11 and data["dynamic"]["false_positives"] == 1
    assert [c["id"] for c in data["cases"] if not c["passed"]] == ["below"]
    cfg.agent_max_replans = 0
    data = client.post("/business/agent-evaluation").json()
    # 禁用扩图后仍能发现错误信号。单独恢复核查线后才只剩六个漏核查场景。
    assert data["passed"] == 5 and data["dynamic"]["false_positives"] == 0
    below = next(c for c in data["cases"] if c["id"] == "below")
    assert below["dynamic"]["failures"] == ["信号识别"]
    cfg.agent_margin_gap_pp = 5
    data = client.post("/business/agent-evaluation").json()
    assert data["passed"] == 6 and data["dynamic"]["verified"] == 0
    assert data["dynamic"]["recall"] == 0 and data["dynamic"]["precision"] is None


def test_requested_live_mode_with_fallback_is_never_scored_as_model_success(client):
    cfg = client.app.state.settings
    cfg.agent_token_budget = 0
    data = asyncio.run(benchmark(cfg, CASES[:1], use_model=True))
    assert not data["passed"] and data["cases"][0]["failures"] == ["模型回退"]
    assert data["dynamic"]["verified"] == 1 and data["dynamic"]["fallbacks"] == 3
    assert "not-a-real-key" not in json.dumps(data)
    assert data["dynamic"]["roles"]["replan"]["fallbacks"] == 1


@pytest.mark.parametrize(
    ("key", "node", "field", "value", "reason"),
    [
        ("gap", "cost_check", "profit", 0, "核查范围"),
        ("gap", "order_check", "losses", 0, "核查范围"),
        ("gap", "risk", "verified_count", 1, "核查范围"),
        ("gap", "answer", "summary", "只返回指标", "结果交付"),
        ("report", "report", "lines", [], "结果交付"),
        ("report", "review", "draft", {}, "结果交付"),
    ],
)
def test_adding_nodes_without_correct_evidence_or_delivery_does_not_score(
    client, key, node, field, value, reason
):
    cfg = client.app.state.settings
    case = next(c for c in CASES if c.key == key)

    async def run():
        return [e async for e in collaborate(cfg, case.goal, case.csv, False)]

    events = asyncio.run(run())
    assert score(case, events, Limits.read(cfg))["verified"]
    output = next(e for e in events if e["node"] == node and e["state"] == "done")
    output["data"][field] = value
    result = score(case, events, Limits.read(cfg))
    assert result["expanded"] and not result["verified"] and reason in result["failures"]


@pytest.mark.parametrize("key", ["may", "year"])
def test_published_demos_have_replayable_evidence_and_no_order_rows(key, tmp_path):
    case = next(c for c in CASES if c.key == key)
    events = json.loads((ROOT / "frontend" / SCENARIOS[key][1]).read_text(encoding="utf-8"))
    result = score(case, events, Limits())
    assert result["initial"] == 2 and result["source"] == "DeepSeek" and not result["fallbacks"]
    assert not result["failures"] and result["verified"] == result["expanded"] == bool(case.finding)
    assert all("rows" not in e.get("data", {}) and "order_id" not in str(e) for e in events)
    demo = tmp_path / "demo.json"
    metric = next(e for e in events if e.get("observation"))["data"]
    metric["rows"] = [{"order_id": "not-public"}]
    save(events, path=demo, scenario=key)
    payload = demo.read_text(encoding="utf-8")
    assert "not-public" not in payload
    metric["sample"] = False
    with pytest.raises(SystemExit):
        save(events, path=demo, scenario=key)
    assert demo.read_text(encoding="utf-8") == payload
