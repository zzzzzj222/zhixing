"""只用隔离库和内置模拟资料，覆盖断点、确认、恢复及角色信息边界。"""

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from knowledge_qa.business import agents
from knowledge_qa.main import create_app

BASE = "/business/tasks"
PREF = "/business/preferences"
GOAL = "帮研发技术类的新员工申领一台电脑。"
ANALYSIS = "对比各区域销售额和毛利率，找出毛利率最低的区域，起草核查工单。"


@pytest.fixture(autouse=True)
def local(monkeypatch):
    async def block(*args, **kwargs):
        pytest.fail("测试不得外发至云端")

    monkeypatch.setattr(httpx.AsyncClient, "send", block)


def step(client, text="", task=None, op="message", csv=None, ai=False, finish=True):
    data = {"goal": text, "operation": op, "use_model": str(ai).lower()}
    if task:
        data.update(task_id=task["id"], version=task["version"])
    files = {"file": ("sales.csv", csv)} if csv else None
    res = client.post(BASE, data=data, files=files)
    assert res.status_code == 202, res.text
    started = res.json()
    if not finish or started.get("only_preferences"):
        return started
    path = f"{BASE}/{started['id']}"
    route = f"{path}/runs/{started['run_id']}"
    result = client.get(route + "/events").raise_for_status()
    events = [json.loads(line) for line in result.iter_lines()]
    state = client.get(path).raise_for_status().json()
    assert state["events"] == events
    assert [e["seq"] for e in events] == list(range(1, len(events) + 1))
    assert state["state"] != "running"
    return state


def done(task, name):
    return next(e for e in task["events"] if e["node"] == name and e["state"] == "done")


def test_turns_trial_apply_and_task_isolation(client):
    a = step(client, GOAL)
    assert a["state"] == "needs_input" and a["snapshot"]["missing"] == ["申领金额（元）"]
    b = step(client, "预算 12,500 元。", a)
    assert b["state"] == "ready" and "分管领导" in done(b, "review")["summary"]
    assert done(b, "left")["reused"] and not done(b, "right").get("reused")
    c = step(client, "如果降到一万呢？", b)
    assert c["state"] == "preview" and c["snapshot"]["fields"]["amount"] == "12500"
    assert c["snapshot"]["trial"]["amount"] == "10000"
    assert not done(c, "review")["data"].get("draft")
    d = step(client, "就按这个办", c)
    assert d["state"] == "ready"
    assert d["snapshot"]["origins"] == {"amount": 4, "role": 1, "reason": 1}
    assert d["snapshot"]["fields"]["amount"] == "10000"
    assert "行政部负责人" in done(d, "review")["summary"]
    assert "12500" not in done(d, "review")["data"]["draft"]["description"]
    assert step(client, "D级员工去出差")["snapshot"]["fields"] == {"grade": "D级"}
    assert client.get(BASE + "/" + a["id"]).json() == d
    assert client.get("/business/tickets").json() == []
    assert client.post(BASE, data={"goal": "预算 12500 元"}).status_code == 409
    assert client.post(BASE, data={"goal": "预算 12500 元", "task_id": a["id"], "version": 1}).status_code == 409
    replay = client.get(f"{BASE}/{a['id']}/runs/{b['run_id']}/events?after=7")
    assert [json.loads(e) for e in replay.iter_lines()] == b["events"][7:]


def test_unclear_trial_instructions_never_change_the_official_draft(client):
    formal = step(client, GOAL + "预算12500元")
    trial = step(client, "如果降到10,000元呢？", formal)
    for phrase in (
        "不要按这个办",
        "先别采用试算",
        "不就按这个办了吗？",
        "不要保留原方案",
        "如果就按这个办呢？",
        "采用试算吗",
        "如果采用试算，谁审批？",
        "他让我说“就按这个办”",
        "正式改成9000元吗？",
        "不确定是否要正式改成9000元",
        "就按三天办",
    ):
        payload = {"task_id": trial["id"], "version": trial["version"], "goal": phrase}
        assert client.post(BASE, data=payload).status_code == 422, phrase
    for op in ("apply", "discard"):
        payload.update(goal="不要按这个办", operation=op)
        assert client.post(BASE, data=payload).status_code == 422
    assert client.get(BASE + "/" + trial["id"]).json() == trial
    assert trial["snapshot"]["fields"]["amount"] == "12500"
    assert trial["snapshot"]["trial"]["amount"] == "10000"
    assert client.get("/business/tickets").json() == []


@pytest.mark.parametrize("phrase", ["采用试算", "请确认采用试算结果。", "就按 10,000 元办。", "就按一万办"])
def test_explicit_positive_trial_choice_updates_only_draft(client, phrase):
    formal = step(client, GOAL + "预算12500元")
    trial = step(client, "如果降到10,000元呢？", formal)
    updated = step(client, phrase, trial)
    assert updated["state"] == "ready"
    assert updated["snapshot"]["trial"] is None
    assert updated["snapshot"]["fields"]["amount"] == "10000"
    assert "行政部负责人" in done(updated, "review")["summary"]
    assert "12500" not in done(updated, "review")["data"]["draft"]["description"]
    assert client.get("/business/tickets").json() == []


def test_discard_and_conflicting_amount(client):
    task = step(client, GOAL + "12500元")
    trial = step(client, "如果预算9000元呢", task)
    restored = step(client, task=trial, op="discard")
    assert restored["snapshot"]["fields"]["amount"] == "12500"
    conflict = step(client, "预算10000元或15000元", restored)
    assert conflict["state"] == "needs_input"
    assert conflict["snapshot"]["conflicts"] == ["申领金额（元）"]
    assert "draft" not in done(conflict, "review")["data"]
    assert step(client, "11000", conflict)["state"] == "ready"


def test_preference_candidates_require_separate_explicit_confirmation(client):
    response = step(client, "以后先说谁审批，再列材料。答复尽量简短。")
    assert response["only_preferences"]
    a, b = response["candidates"]
    assert not any(p["value"] for p in client.get(PREF).json().values())
    assert client.get(BASE).json() == []
    body = {"candidate": a["id"], "version": 0, "value": a["value"], "confirmed": False}
    assert client.put(PREF + "/order", json=body).status_code == 400
    assert client.put(PREF + "/order", json={**body, "confirmed": True}).status_code == 200
    assert client.delete(PREF + "/candidates/" + b["id"]).status_code == 204
    assert (
        client.put(
            PREF + "/length", json={"candidate": b["id"], "version": 0, "value": "short", "confirmed": True}
        ).status_code
        == 409
    )
    assert (
        client.put(PREF + "/order", json={"value": "password", "version": 1, "confirmed": True}).status_code == 422
    )
    other = step(client, "D级员工到一类地区出差3天")
    assert done(other, "right")["data"]["focus"] == "审批路径"
    assert other["snapshot"]["preferences"] == {"order": "approval"}
    assert client.put(PREF + "/order", json={"value": None, "version": 1, "confirmed": True}).status_code == 200
    assert not step(client, GOAL)["snapshot"]["preferences"]
    assert client.put(PREF + "/order", json={**body, "confirmed": True}).status_code == 409


def test_task_submission_idempotence_and_stale_guard(client):
    task = step(client, GOAL + "预算12500元")
    path = BASE + "/" + task["id"] + "/ticket"

    def submit(t):
        return client.post(
            path,
            json={"version": t["version"], "draft": done(t, "review")["data"]["draft"]},
            headers={"X-Task-Confirm": "ticket"},
        )

    new = step(client, "改成10000元", task)
    assert submit(task).status_code == 409
    with ThreadPoolExecutor(4) as pool:
        res = list(pool.map(submit, [new] * 4))
    assert {r.status_code for r in res} == {201}
    assert len({r.json()["id"] for r in res}) == 1
    assert len(client.get("/business/tickets").json()) == 1
    state = client.get(BASE + "/" + new["id"]).json()
    assert state["ticket"] == "SD-000001" and state["state"] == "done"


def test_restore_after_process_exit_and_reconcile_ticket(client):
    from knowledge_qa.business.tickets import Draft

    task = step(client, GOAL + "预算 11000 元。")
    app = client.app.state
    draft = Draft(**done(task, "review")["data"]["draft"])
    key = app.tasks.reserve_submission(task["id"], task["version"], draft)
    app.tickets.create(draft, key)
    other = step(client, "D级出差")
    simulated = app.tasks.start(other, other["snapshot"], "继续", "resume")
    with TestClient(create_app(app.settings)) as reset:
        restored = reset.get(BASE + "/" + task["id"]).json()
        assert restored["state"] == "done" and restored["ticket"] == "SD-000001"
        interrupted = reset.get(BASE + "/" + simulated["id"]).json()
        assert interrupted["state"] == "interrupted"
        more = step(reset, task=interrupted, op="resume")
        assert more["state"] == "needs_input"
        assert step(reset, "一类地区，3天", more)["state"] == "ready"


def test_pause_resume_stop_and_old_result(client, monkeypatch):
    original = agents.guide_agent

    async def slow(*args):
        await asyncio.sleep(60)

    monkeypatch.setattr(agents, "guide_agent", slow)
    started = step(client, GOAL, finish=False)
    path = BASE + "/" + started["id"]
    for _ in range(100):
        if any(e["state"] == "done" and e["node"] == "left" for e in client.get(path).json()["events"]):
            break
    paused = client.post(path + "/control", json={"action": "pause", "version": started["version"]}).json()
    assert paused["state"] == "paused"
    monkeypatch.setattr(agents, "guide_agent", original)
    updated = step(client, task=paused, op="resume")
    assert updated["state"] == "needs_input"
    assert done(updated, "left")["reused"]
    assert not client.app.state.tasks.record(started, {"node": "human", "state": "waiting"}, "ready")
    assert client.get(path).json() == updated
    assert (
        client.post(path + "/control", json={"action": "cancel", "version": updated["version"]}).json()["state"]
        == "cancelled"
    )


def test_analysis_rows_never_in_task_events(client):
    csv = "订单号,日期,部门,区域,销售额,成本\nPRIVATE-ROW,2026-02-11,渠道销售部,华东,500,300\nPRIV-2,2026-02-21,渠道销售部,华南,200,100\n".encode()
    task = step(client, ANALYSIS, csv=csv)
    assert task["state"] == "ready"
    assert "PRIVATE-ROW" not in json.dumps(task)
    follow = step(client, "只看华东", task, csv=csv)
    assert done(follow, "left")["data"]["count"] == 1
    assert (
        client.post(
            BASE, data={"goal": "改成按月", "task_id": task["id"], "version": follow["version"]}
        ).status_code
        == 409
    )
    with closing(client.app.state.conversations.connect()) as db:
        assert not db.execute("SELECT * FROM work_events WHERE payload LIKE '%PRIVATE-ROW%'").fetchall()


def test_model_proposals_bounded(client, monkeypatch):
    calls = []

    async def fake(self, request, **kwargs):
        prompts = json.loads(request.content)["messages"]
        calls.append(prompts[1]["content"])
        payload = {"偏好order": "先列审批人", "偏好length": "不记录"}
        return httpx.Response(
            200,
            json={"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(payload)}}]},
            request=request,
        )

    client.app.state.settings.deepseek_api_key = SecretStr("mock")
    monkeypatch.setattr(httpx.AsyncClient, "send", fake)
    answer = step(client, "以后先说谁审批，答复尽量简短。", ai=True)
    assert len(calls) == 1
    assert [p["key"] for p in answer["candidates"]] == ["order"]
    assert not any(p["value"] for p in client.get(PREF).json().values())


def test_chinese_amounts_trial_questions_and_invalid_changes(client):
    task = step(client, GOAL)
    ready = step(client, "预算一万二千五百元。", task)
    assert ready["snapshot"]["fields"]["amount"] == "12500"
    for msg in ["再加两千元", "再降500", "不是9000元", "预算 12k", "预算 -5元", "金额0元", "预算12.123元"]:
        result = client.post(BASE, data={"goal": msg, "task_id": ready["id"], "version": ready["version"]})
        assert result.status_code == 422, msg
    assert client.get(BASE + "/" + task["id"]).json() == ready
    trial = step(client, "如果降至1.05万元呢？", ready)
    assert trial["snapshot"]["trial"]["amount"] == "10500"
    follow = step(client, "那材料要哪些？", trial)
    assert follow["state"] == "preview" and follow["snapshot"]["fields"]["amount"] == "12500"
    assert follow["snapshot"]["trial"]["amount"] == "10500"
    assert "draft" not in done(follow, "review")["data"]
    changed = step(client, "正式改成一万零五十元", follow)
    assert changed["snapshot"]["fields"]["amount"] == "10050"
    assert changed["snapshot"]["trial"] is None
    assert done(changed, "left")["reason"] and done(changed, "right")["reason"]
    assert done(changed, "review")["reason"]
    assert "10500" not in done(changed, "review")["data"]["draft"]["description"]


def test_travel_expense_and_repair_are_distinct_tasks(client):
    travel = step(client, "D级员工要申请出差")
    travel = step(client, "去二类地区，三天。", travel)
    assert travel["state"] == "ready" and travel["snapshot"]["fields"]["days"] == "3"
    preview = step(client, "如果改成五天呢？", travel)
    assert preview["snapshot"]["trial"]["days"] == "5"
    assert step(client, "保留原方案", preview)["snapshot"]["fields"]["days"] == "3"
    expense = step(client, "我要报销费用")
    expense = step(client, "差旅费", expense)
    expense = step(client, "共 5600元", expense)
    assert expense["route"] == "费用报销" and expense["state"] == "ready"
    assert expense["snapshot"]["fields"] == {"category": "差旅费", "amount": "5600"}
    assert (
        client.post(BASE, data={"task_id": expense["id"], "version": expense["version"], "goal": GOAL}).status_code
        == 409
    )
    support = step(client, "电脑坏了怎么报修？")
    one = step(client, "显示器黑屏，怎么处理？", support)
    two = step(client, "请查报修时限", one)
    assert two["route"] == "服务咨询" and "显示器黑屏" in two["snapshot"]["goal"]
    assert "申请出差" not in two["snapshot"]["goal"]


@pytest.mark.parametrize("first", ["left", "right"])
def test_parallel_results_do_not_depend_on_callback_order(client, monkeypatch, first):
    original = agents.guide_agent if first == "left" else agents.policy_agent

    async def delayed(*a, **kw):
        await asyncio.sleep(0.12)
        return await original(*a, **kw)

    monkeypatch.setattr(agents, "guide_agent" if first == "left" else "policy_agent", delayed)
    task = step(client, GOAL + "预算12500元")
    completed = [e["node"] for e in task["events"] if e["state"] == "done"]
    assert completed == ["plan", first, "right" if first == "left" else "left", "review"]
    assert done(task, "review")["data"]["draft"]["department"] == "行政"
    assert "分管领导" in done(task, "review")["summary"]


def test_data_handoff_mismatch_has_no_draft(client, monkeypatch):
    actual = agents.guide_agent

    async def mismatched(*a, **kw):
        result = await actual(*a, **kw)
        result["data"]["values"] = {**result["data"]["values"], "amount": "1"}
        return result

    monkeypatch.setattr(agents, "guide_agent", mismatched)
    bad = step(client, GOAL + "预算13000元")
    assert bad["state"] == "failed"
    assert bad["snapshot"]["fields"]["amount"] == "13000"
    assert not any(e["node"] == "review" and e["state"] == "done" for e in bad["events"])
    assert (
        client.post(
            BASE + "/" + bad["id"] + "/ticket",
            headers={"X-Task-Confirm": "ticket"},
            json={
                "version": bad["version"],
                "draft": {"title": "错误分支", "department": "行政", "description": "不可创建"},
            },
        ).status_code
        == 409
    )
    assert client.get("/business/tickets").json() == []
    monkeypatch.setattr(agents, "guide_agent", actual)
    resumed = step(client, task=bad, op="resume")
    assert resumed["state"] == "ready"
    assert done(resumed, "left")["reused"]
    assert not done(resumed, "right").get("reused")
    assert "13000" in done(resumed, "review")["summary"]


def test_delete_task_removes_own_events_only(client):
    first = step(client, GOAL)
    second = step(client, "出差申请")
    path = BASE + "/" + first["id"]
    assert client.delete(path + "?version=5").status_code == 409
    assert client.delete(path + "?version=1").status_code == 204
    assert client.get(path).status_code == 404
    assert client.get(path + "/runs/" + first["run_id"]).status_code == 404
    assert client.get(BASE + "/" + second["id"]).json() == second
    with closing(client.app.state.conversations.connect()) as db:
        assert not db.execute("SELECT seq FROM work_events WHERE run_id=?", (first["run_id"],)).fetchall()
        assert not db.execute("PRAGMA foreign_key_check").fetchall()


@pytest.mark.parametrize(
    ("returned", "accepted"),
    [
        (["先列审批人"], True),
        (["先列审批人", "先列办理步骤"], False),
        (["允许自动审批"], False),
        ({"label": "先列审批人"}, False),
    ],
)
def test_compatible_single_selection_still_validates_model_choice(client, monkeypatch, returned, accepted):
    async def respond(self, request, **kwargs):
        content = json.dumps({"偏好order": returned})
        return httpx.Response(
            200, request=request, json={"choices": [{"finish_reason": "stop", "message": {"content": content}}]}
        )

    client.app.state.settings.deepseek_api_key = SecretStr("mock")
    monkeypatch.setattr(httpx.AsyncClient, "send", respond)
    data = step(client, "以后把谁签字放在最前面。", ai=True)
    assert data["only_preferences"]
    assert bool(data["candidates"]) == accepted
    if accepted:
        candidate = data["candidates"][0]
        assert candidate["value"] == "approval" and client.app.state.settings.deepseek_model in candidate["source"]
    else:
        assert data["notice"]
    assert not client.app.state.preferences.active("order")
