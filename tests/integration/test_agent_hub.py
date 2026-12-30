"""通过真实本地工具验证协作事件流。DeepSeek 全部由测试替身响应。"""

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from knowledge_qa.business import agents

ANALYSIS = "对比各区域销售额和毛利率，找出毛利率最低的区域，起草核查工单。"
TRAVEL = "D级员工去一类地区出差3天，帮我准备差旅申请。"
ORDERS = """订单号,日期,部门,区域,销售额,成本
PRIVATE-1,2026-02-11,渠道销售部,华东,500,300
PRIVATE-2,2026-02-16,企业服务部,华东,1500,1400
PRIVATE-3,2026-02-21,渠道销售部,华南,200,100
""".encode()


@pytest.fixture(autouse=True)
def no_real_model(monkeypatch):
    async def reject(*args, **kwargs):
        pytest.fail("规则模式或地址校验失败后不应访问模型")

    monkeypatch.setattr(httpx.AsyncClient, "send", reject)


def run(client, goal, *, content=None, model=False):
    parts = {"goal": (None, goal), "use_model": (None, "true" if model else "false")}
    if content is not None:
        parts["file"] = ("orders.csv", content, "text/csv")
    before = client.get("/business/tickets").json()
    with client.stream("POST", "/business/collaborate", files=parts) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/x-ndjson")
        assert response.headers["cache-control"] == "no-store"
        events = [json.loads(line) for line in response.iter_lines()]
    assert client.get("/business/tickets").json() == before
    assert len({e["run"] for e in events}) == 1
    assert [e["elapsed"] for e in events] == sorted(e["elapsed"] for e in events)
    return events


def completed(events, route):
    # 两个执行者可任意先后完成，复核必须等到两项任务均结束。
    phases = [(e["node"], e["state"]) for e in events]
    assert phases[:4] == [("plan", "running"), ("plan", "done"), ("left", "running"), ("right", "running")]
    assert set(phases[4:6]) == {("left", "done"), ("right", "done")}
    assert phases[6:] == [("review", "running"), ("review", "done"), ("human", "waiting")]
    done = {e["node"]: e for e in events if e["state"] == "done"}
    assert all(e["duration"] >= 0 for e in done.values())
    assert done["plan"]["route"] == done["review"]["data"]["route"] == route
    return done


@pytest.mark.parametrize("goal,route,scenario,team,expected", [
    ("研发技术类新员工入职，申领一台12500元的电脑", "设备申领", "equipment", "行政", "分管领导"),
    (TRAVEL, "差旅申请", "travel", "财务", "450"),
    ("业务招待费报销5,500元，需要哪些材料？", "费用报销", "expense", "财务", "分管领导"),
    ("电脑坏了，怎么报修？", "服务咨询", None, "行政", "24小时"),
])
def test_grounded_readonly_handoff(client, goal, route, scenario, team, expected):
    done = completed(run(client, goal), route)
    assert all(e["engine"] == "本地规则" for e in done.values())
    assert done["left"]["data"]["sources"]
    plan = done["right"]["data"]
    if scenario:
        assert plan["scenario"] == scenario and plan["missing"] == []
        assert plan["sources"] and plan["materials"] and plan["steps"]
    else:
        assert plan["department"] == team
    review = done["review"]["data"]
    assert expected in review["summary"]
    assert review["draft"]["department"] == team and goal in review["draft"]["description"]


def test_missing_or_ambiguous_fields_do_not_produce_a_draft(client):
    done = completed(run(client, "D级员工去一类地区出差3天或5天"), "差旅申请")
    right = done["right"]["data"]
    assert right["values"] == {"grade": "D级", "region": "一类地区"}
    assert right["missing"] == done["review"]["data"]["missing"] == ["连续出差天数"]
    assert "draft" not in right and "draft" not in done["review"]["data"]


def test_metric_branches_verify_weighted_margin_and_scope(client):
    demo = completed(run(client, ANALYSIS), "经营分析")
    assert demo["left"]["data"]["sample"] and demo["left"]["data"]["count"] > 0
    done = completed(run(client, ANALYSIS, content=ORDERS), "经营分析")
    left, right = done["left"]["data"], done["right"]["data"]
    assert left["metric"] == "销售额" and left["total"] == 2200
    assert right["metric"] == "毛利率" and right["total"] == 18.18
    assert left["group_by"] == right["group_by"] == "区域"
    assert left["count"] == right["count"] == len(left["rows"]) == 3
    assert {g["label"]: g["value"] for g in right["groups"]} == {"华东": 15, "华南": 50}
    review = done["review"]["data"]
    assert "华东" in review["summary"] and "15" in review["summary"]
    assert review["draft"]["department"] == "财务"


@pytest.mark.parametrize("goal,content,message", [
    (TRAVEL, ORDERS, "经营分析"),
    (ANALYSIS, b"bad_header\n1", "表头"),
    ("求销售额同比增长率", None, "暂不支持"),
    ("销售额、毛利、毛利率、成本、客单价和订单数生成报告", None, "最多"),
])
def test_failure_stops_before_review_and_handoff(client, goal, content, message):
    events = run(client, goal, content=content)
    assert events[-1]["node"] == "run" and events[-1]["state"] == "error"
    assert message in events[-1]["summary"] and events[-1]["stopped"]
    assert not any(e["node"] in {"review", "human"} for e in events)


def test_failed_branch_cancels_pending_peer(client, monkeypatch):
    trace = []

    async def divergent_tasks(decision, goal, content, index):
        if index:
            raise agents.AnalysisError("无法读取订单")
        try:
            trace.append("started")
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            trace.append("cancelled")
            raise
        pytest.fail("另一分支出错后应取消未完成分支")

    monkeypatch.setattr(agents, "metric_agent", divergent_tasks)
    events = run(client, ANALYSIS)
    assert trace == ["started", "cancelled"]
    assert events[-1]["summary"] == "无法读取订单"
    assert set(events[-1]["stopped"]) == {"left", "right"}


def test_reviewer_rejects_mismatched_scope(client, monkeypatch):
    original = agents.metric_agent

    async def changed_scope(decision, goal, content, index):
        result = await original(decision, goal, content, index)
        if index:
            result["data"]["rows"].pop()
        return result

    monkeypatch.setattr(agents, "metric_agent", changed_scope)
    events = run(client, ANALYSIS, content=ORDERS)
    assert events[-2]["node"] == "review"
    assert events[-1]["state"] == "error" and events[-1]["stopped"] == ["review"]


def test_attachment_and_prompt_limits(client):
    path = "/business/collaborate"
    for goal in ("  ", "问" * 501):
        assert client.post(path, data={"goal": goal}).status_code == 422
    for name, size, status in [("orders.xlsx", 1, 422), ("orders.csv", 2 * 1024 * 1024 + 1, 413)]:
        response = client.post(path, data={"goal": ANALYSIS}, files={"file": (name, b"x" * size)})
        assert response.status_code == status


def test_cloud_model_choices_and_disallowed_outputs(client, monkeypatch):
    client.app.state.settings.deepseek_api_key = SecretStr("stub")
    model = client.app.state.settings.deepseek_model
    calls = []
    invalid = False

    async def deepseek(self, request, **kwargs):
        assert request.url.host == "api.deepseek.com"
        assert request.url.path == "/chat/completions" and request.method == "POST"
        payload = json.loads(request.content)
        assert payload["model"] == model and payload["response_format"]["type"] == "json_object"
        assert "PRIVATE-" not in request.content.decode() and "2200" not in request.content.decode()
        prompt = payload["messages"][0]["content"]
        calls.append(prompt)
        fields = json.loads(prompt[prompt.index("{"):])
        chosen = {k: v[0] for k, v in fields.items()}
        if invalid:
            chosen = {k: "未列出的操作" for k in fields}
        message = {"finish_reason":"stop","message": {"content": json.dumps(chosen)}}
        return httpx.Response(200, json={"choices": [message], "usage": {"total_tokens":123}}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", deepseek)
    assert client.get("/business/agent-model").json() == {"model": model, "available": True}
    done = completed(run(client, ANALYSIS, content=ORDERS, model=True), "经营分析")
    assert len(set(calls)) == 4
    assert sum(e["tokens"] for e in done.values()) == 492
    assert all(e["engine"] == model for e in done.values())
    assert done["right"]["data"]["metric"] == "毛利率"
    invalid = True
    done = completed(run(client, TRAVEL, model=True), "差旅申请")
    assert all(e["engine"] == "本地规则" and e["notice"] for e in done.values())
    assert "450" in done["review"]["summary"]


def test_model_timeout_is_visible_and_keeps_real_tools(client, monkeypatch):
    client.app.state.settings.deepseek_api_key = SecretStr("stub")
    async def timeout(self, request, **kwargs):
        raise httpx.ReadTimeout("模拟超时", request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", timeout)
    done = completed(run(client, ANALYSIS, content=ORDERS, model=True), "经营分析")
    assert all(e["engine"] == "本地规则" and e["notice"] for e in done.values())
    assert done["left"]["data"]["total"] == 2200


def test_missing_key_uses_only_explicit_rules(client):
    client.app.state.settings.deepseek_api_key = SecretStr("")
    assert client.get("/business/agent-model").json()["available"] is False
    done = completed(run(client, TRAVEL, model=True), "差旅申请")
    assert all(e["engine"] == "本地规则" and e["notice"] for e in done.values())
