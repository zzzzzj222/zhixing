"""意图判定、任务版本和模型边界。只访问测试库和模拟 HTTP。"""

import json

import httpx
import pytest
from pydantic import SecretStr

BASE = "/business/tasks"


def advance(client, goal, previous=None, *, model=False):
    form = {"goal": goal, "use_model": str(model).lower()}
    if previous:
        form.update(task_id=previous["id"], version=previous["version"])
    run = client.post(BASE, data=form).raise_for_status().json()
    path = f"{BASE}/{run['id']}"
    client.get(f"{path}/runs/{run['run_id']}/events").raise_for_status()
    return client.get(path).raise_for_status().json()


def result(task, node):
    return next(e for e in task["events"] if e["node"] == node and e["state"] == "done")


def test_switch_unknown_and_negation_do_not_modify_task(client):
    original = advance(client, "研发新员工申请电脑，预算12500元")
    fields = {"task_id": original["id"], "version": original["version"]}
    for goal, code, kind in [
        ("帮我处理一下", 422, "ambiguous"),
        ("审核这张发票", 422, "handoff"),
        ("取消当前任务", 422, "control"),
        ("不要申请电脑，预算一万元", 422, "negative"),
        ("我要报销会议费800元", 409, "switch"),
        ("不要申请电脑，帮我报修", 409, "switch"),
        ("申请电脑，顺便统计各地区销售额", 422, "multiple"),
    ]:
        response = client.post(BASE, data={**fields, "goal": goal})
        assert response.status_code == code
        assert response.json()["clarification"]["kind"] == kind
    assert client.get(BASE + "/" + original["id"]).json() == original
    assert len(client.get(BASE).json()) == 1
    assert client.get("/business/tickets").json() == []


def test_lodging_followup_reuses_fields_and_stays_readonly(client):
    start = advance(client, "D级员工去一类地区出差3天，住宿一共能报多少？")
    assert start["state"] == "needs_input" and start["snapshot"]["missing"] == ["实际住宿夜数"]
    for phrase in ["住四晚", "住两晚或者三晚", "住1晚，另住2晚", "不是住两晚"]:
        res = client.post(BASE, data={"task_id": start["id"], "version": start["version"], "goal": phrase})
        assert res.status_code == 422
    end = advance(client, "住两晚", start)
    assert end["state"] == "answered"
    assert not end["snapshot"]["plan"]["handoff"]
    assert "900 元" in result(end, "answer")["summary"]
    assert result(end, "review")["data"]["readonly"]
    assert not any("draft" in e.get("data", {}) for e in end["events"])
    intent = end["snapshot"]["intent"]
    assert intent["action"] == "查询住宿标准"
    assert intent["slots"][-1] == {"label": "实际住宿", "value": "2 晚", "turn": 2}
    assert intent == result(end, "plan")["intent"]
    assert all(x["turn"] == 1 for x in intent["slots"][:-1])
    assert not client.get("/business/tickets").json()


def test_compound_request_and_hypothesis_have_separate_semantics(client):
    trip = advance(client, "D级去一类地区出差3天，住2晚，查住宿标准，算最高能报销多少，再帮我生成出差申请")
    assert trip["state"] == "ready"
    assert "900 元" in result(trip, "review")["data"]["draft"]["description"]
    assert trip["snapshot"]["intent"]["secondary"] == ["制度查询", "住宿费测算"]
    demo = advance(client, "研发新员工申请电脑，预算12500元，如果降到10000元呢？")
    assert demo["state"] == "preview"
    assert "分管领导" in demo["snapshot"]["base_summary"]
    assert demo["snapshot"]["fields"]["amount"] == "12500"
    assert demo["snapshot"]["trial"]["amount"] == "10000"
    assert demo["snapshot"]["intent"]["secondary"] == ["比较方案"]
    final = advance(client, "算了，还是之前那个", demo)
    assert final["state"] == "ready" and final["snapshot"]["trial"] is None
    assert final["snapshot"]["fields"]["amount"] == "12500"


def test_policy_and_booking_in_same_domain(client):
    query = advance(client, "我不是要申领电脑，而是想问旧电脑怎么退还")
    assert query["state"] == "answered" and query["snapshot"]["intent"]["excluded"]
    assert "最后工作日" in result(query, "answer")["summary"]
    assert query["snapshot"]["intent"]["secondary"] == ["设备归还"]
    onboarding = advance(client, "新入职可以配电脑吗")
    assert "岗位配置标准" in result(onboarding, "answer")["summary"]
    repair = advance(client, "电脑坏了，不要建单")
    assert repair["state"] == "answered" and "24小时" in result(repair, "answer")["summary"]
    assert not any(e["node"] == "human" for e in repair["events"])
    apply = advance(client, "我要申请电脑，先查查电脑申领标准")
    assert apply["route"] == "设备申领" and "制度查询" in apply["snapshot"]["intent"]["secondary"]


@pytest.mark.parametrize("reply", ["设备换新", "直接审批", "超时", "不确定"])
def test_model_only_ranks_existing_options(client, monkeypatch, reply):
    client.app.state.settings.deepseek_api_key = SecretStr("test")
    calls = []

    async def send(self, request, **kwargs):
        calls.append(request)
        if reply == "超时":
            raise httpx.ReadTimeout("test")
        content = json.dumps({"推荐方向": reply})
        return httpx.Response(
            200,
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": content}}],
                "usage": {"total_tokens": 30},
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    data = {"goal": "我的电脑不行了，帮我处理一下", "use_model": "true"}
    response = client.post(BASE, data=data)
    assert response.status_code == 422
    clarification = response.json()["clarification"]
    assert len(calls) == 1
    assert clarification["usage"]["calls"] == 1
    assert len(clarification["options"]) == 4
    if reply == "设备换新":
        assert clarification["suggestion"] == clarification["options"][0]["label"] == reply
    else:
        assert "suggestion" not in clarification
        if reply != "不确定":
            assert clarification["notice"]
    assert client.get(BASE).json() == [] and not client.get("/business/tickets").json()
    assert client.post(BASE, data={"goal": "帮我处理一下", "use_model": "false"}).status_code == 422
    assert len(calls) == 1


def test_no_blind_dispatch_on_streaming_endpoint(client):
    stream = client.post(
        "/business/collaborate", data={"goal": "帮忙处理一下", "use_model": "false"}
    ).raise_for_status()
    events = [json.loads(s) for s in stream.iter_lines()]
    assert [(e["node"], e["state"]) for e in events] == [("plan", "running"), ("plan", "waiting")]
    assert events[-1]["clarification"]["kind"] == "ambiguous"


def test_selection_keeps_conditions_and_does_not_run_in_background(client):
    response = client.post(BASE, data={"goal": "研发新员工申请电脑，预算12,500元，另外分析销售额"})
    choices = response.json()["clarification"]["options"]
    assert [item["label"] for item in choices] == ["设备申领", "经营分析"]
    assert client.get(BASE).json() == []
    draft = advance(client, choices[0]["text"] + "，如果降到一万呢？")
    assert draft["snapshot"]["fields"]["amount"] == "12500"
    assert draft["snapshot"]["trial"]["amount"] == "10000"
    assert len(client.get(BASE).json()) == 1


def test_conflicting_model_plan_cannot_turn_query_into_a_ticket(client, monkeypatch):
    client.app.state.settings.deepseek_api_key = SecretStr("test")

    async def send(self, request, **kwargs):
        prompt = json.loads(request.content)["messages"][0]["content"]
        options = json.loads(prompt[prompt.index("{") :])
        result = {name: values[0] for name, values in options.items()}
        if "业务" in result:
            assert "设备申领" in options["业务"]
            result.update(业务="设备申领", tasks=[{"id": "fake", "agent": "guide"}])
        choice = {"finish_reason": "stop", "message": {"content": json.dumps(result)}}
        return httpx.Response(200, json={"choices": [choice], "usage": {"total_tokens": 42}}, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    query = advance(client, "如何归还电脑？", model=True)
    event = result(query, "plan")
    assert "模型建议设备申领" in event["notice"] and event["graph"]["source"] == "本地规则"
    assert query["state"] == "answered" and not event["graph"]["handoff"]
    assert client.get("/business/tickets").json() == []
