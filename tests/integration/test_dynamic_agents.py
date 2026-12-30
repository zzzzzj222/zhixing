"""验证动态规划、运行时扩图、预算与跨轮恢复。所有业务数据均为虚构。"""

import asyncio
import json

import httpx
import pytest
from pydantic import SecretStr

from knowledge_qa.business import agents
from knowledge_qa.business.planning import (
    Budget,
    Limits,
    Node,
    Plan,
    PlanError,
    validate,
)
from knowledge_qa.business.scheduler import schedule

BASE = "/business/tasks"
DATA = """订单号,日期,部门,区域,销售额,成本
PRIVATE-1,2026-02-11,销售部,华东,500,300
PRIVATE-2,2026-02-16,企业服务部,华东,1500,1400
PRIVATE-3,2026-02-21,销售部,华南,200,100
""".encode()
GOAL = "按区域分析销售额、毛利率，排查异常，生成报告"


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    async def forbidden(*args, **kwargs):
        pytest.fail("测试不得使用真实模型")

    monkeypatch.setattr(httpx.AsyncClient, "send", forbidden)


def task(client, goal, previous=None, *, model=False, data=None, op="message"):
    fields = {"goal": goal, "operation": op, "use_model": str(model).lower()}
    if previous:
        fields.update(task_id=previous["id"], version=previous["version"])
    files = {"file": ("demo.csv", data)} if data else None
    started = client.post(BASE, data=fields, files=files).raise_for_status().json()
    path = f"{BASE}/{started['id']}"
    stream = client.get(f"{path}/runs/{started['run_id']}/events").raise_for_status()
    state = client.get(path).raise_for_status().json()
    assert [json.loads(s) for s in stream.iter_lines()] == state["events"]
    assert "PRIVATE-" not in json.dumps(state)
    return state


def done(state, key):
    return next(e for e in state["events"] if e["node"] == key and e["state"] == "done")


def validate_sequence(state):
    graph = state["snapshot"]["plan"]
    nodes = {n["id"]: n for n in graph["nodes"]}
    completed = set()
    for event in state["events"]:
        key = event["node"]
        if key not in nodes:
            continue
        if event["state"] == "running":
            assert completed.issuperset(nodes[key]["depends_on"])
        else:
            assert key not in completed
            completed.add(key)
    assert len(completed) == len(nodes) == graph["count"] - 1


def test_readonly_policy_and_single_metric_do_not_create_tickets(client):
    query = task(client, "出差结束后，差旅报销期限是多少天？")
    assert query["state"] == "answered"
    assert "15个工作日" in done(query, "answer")["summary"]
    assert done(query, "left")["data"]["sources"]
    assert not done(query, "plan")["graph"]["handoff"]
    assert query["snapshot"]["plan"]["count"] == 2
    got = client.post(
        BASE + "/" + query["id"] + "/ticket",
        json={
            "version": query["version"],
            "draft": {"department": "财务", "description": "模拟任务说明，请核对", "title": "测试提单"},
        },
        headers={"X-Task-Confirm": "ticket"},
    )
    assert got.status_code == 409 and not client.get("/business/tickets").json()
    metric = task(client, "按区域统计订单数", data=DATA)
    assert metric["state"] == "answered" and metric["snapshot"]["plan"]["count"] == 2
    assert done(metric, "left")["data"]["total"] == 3
    assert not any(e["node"] in ("review", "human") for e in metric["events"])


def test_metric_fanout_incremental_reuse_and_invalidation(client):
    initial = task(client, "按区域统计销售额、毛利、订单数", data=DATA)
    assert initial["snapshot"]["plan"]["count"] == 5
    assert [done(initial, key)["data"]["total"] for key in ("left", "right", "metric_orders")] == [
        2200,
        400,
        3,
    ]
    validate_sequence(initial)
    more = task(client, "再加一个成本，生成报告", initial, data=DATA)
    assert more["snapshot"]["plan"]["count"] == 7
    assert done(more, "metric_cost")["data"]["total"] == 1800
    assert not done(more, "metric_cost").get("reused")
    assert all(done(more, key)["reused"] for key in ("left", "right", "metric_orders"))
    assert len(done(more, "report")["data"]["lines"]) == 5
    changed = task(client, "只看华南", more, data=DATA)
    assert done(changed, "left")["data"]["total"] == 200
    assert not any(e.get("reused") for e in changed["events"])
    reordered = task(client, "按区域对比订单数和毛利", changed, data=DATA)
    assert done(reordered, "left")["reused"] and done(reordered, "left")["data"]["total"] == 1
    assert done(reordered, "left")["data"]["context"]["region"] == "华南"


def test_replan_on_verified_signal_only_and_save_history(client):
    state = task(client, GOAL, data=DATA)
    assert state["state"] == "ready"
    assert done(state, "plan")["graph"]["count"] == 6
    graph = done(state, "replan")["graph"]
    assert done(state, "plan")["graph"]["runtime"] == graph["runtime"] == "langgraph"
    assert graph == state["snapshot"]["plan"] and graph["version"] == 2 and graph["count"] == 8
    assert graph["changes"][0]["added"] == ["cost_check", "order_check"]
    assert done(state, "risk")["data"]["candidates"][0]["label"] == "华东"
    assert done(state, "cost_check")["data"]["profit"] == 300
    assert done(state, "order_check")["data"]["count"] == 2
    assert "rows" not in json.dumps(state)
    validate_sequence(state)
    assert state["snapshot"]["usage"]["calls"] == 0
    no_signal = task(client, "按区域排查订单数异常", data=DATA.replace("华东".encode(), "华南".encode()))
    assert done(no_signal, "risk")["data"]["flag_count"] == 0
    assert not no_signal["snapshot"]["plan"]["changes"]
    full = task(client, "对比各区域毛利率、订单数、成本、销售额，排查异常，生成报告", data=DATA)
    assert "上限" in done(full, "replan")["summary"]
    assert full["snapshot"]["plan"]["count"] == 8 and full["snapshot"]["plan"]["version"] == 1
    validate_sequence(full)


def fake_cloud(client, monkeypatch, tasks, extra="不追加"):
    calls = []
    client.app.state.settings.deepseek_api_key = SecretStr("test")

    async def send(self, request, **kwargs):
        payload = json.loads(request.content)
        assert "PRIVATE-" not in request.content.decode() and "2200" not in request.content.decode()
        prompt = payload["messages"][0]["content"]
        options = json.loads(prompt[prompt.index("{") :])
        result = {k: v[0] for k, v in options.items()}
        if "业务" in result:
            result["tasks"] = tasks
        if "追加" in result:
            result["追加"] = extra if extra in options["追加"] else options["追加"][0]
        calls.append(payload)
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": json.dumps(result)}, "finish_reason": "stop"}],
                "usage": {"total_tokens": 75},
            },
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    return calls


def test_model_decides_graph_for_same_open_question_and_two_revisions(client, monkeypatch):
    proposal = [{"id": "s", "agent": "metric", "params": {"metric": "销售额"}}]
    calls = fake_cloud(client, monkeypatch, proposal, "订单核对")
    goal = "做一次经营分析"
    simple = task(client, goal, model=True, data=DATA)
    assert simple["state"] == "answered" and simple["snapshot"]["plan"]["source"] == "DeepSeek"
    assert len(calls) == 2
    proposal.extend(
        [
            {"id": "q", "agent": "review", "depends_on": ["r"]},
            {"id": "r", "agent": "risk", "depends_on": ["s"]},
        ]
    )
    expanded = task(client, goal, model=True, data=DATA.replace(b",200,100", b",200,300"))
    assert expanded["state"] == "ready"
    plan = expanded["snapshot"]["plan"]
    assert plan["source"] == "DeepSeek" and plan["version"] == 3
    assert [c["trigger"] for c in plan["changes"]] == ["risk", "order_check"]
    assert next(n for n in plan["nodes"] if n["id"] == "cost_check")["depends_on"] == ["order_check"]
    assert expanded["snapshot"]["usage"]["tokens"] == 75 * (len(calls) - 2)
    validate_sequence(expanded)


@pytest.mark.parametrize(
    "bad",
    [
        [{"id": "x", "agent": "submit_ticket"}],
        [{"id": "x", "agent": "metric", "params": {"metric": "毛利率", "url": "forbidden"}}],
        [{"id": "x", "agent": "metric", "params": {"metric": "订单数"}}],
        [{"id": "x", "agent": "metric", "params": {"metric": "毛利率"}, "depends_on": ["x"]}],
        [{"id": "x", "agent": "metric", "params": {"metric": "毛利率"}, "depends_on": ["missing"]}],
        [{"id": "x", "agent": "metric", "params": {"metric": "毛利率"}}, {"id": "x", "agent": "review"}],
        [{"id": "x", "agent": "policy"}, {"id": "m", "agent": "review", "depends_on": ["x"]}],
    ],
)
def test_malformed_cross_scope_or_cyclic_plan_safely_falls_back(client, monkeypatch, bad):
    fake_cloud(client, monkeypatch, bad)
    state = task(client, "按区域对比毛利率和订单数", model=True, data=DATA)
    assert done(state, "plan")["graph"]["source"] == "本地规则"
    assert "未采用" in done(state, "plan")["notice"]
    assert "forbidden" not in json.dumps(state)
    assert done(state, "left")["data"]["total"] == 18.18
    validate_sequence(state)


def test_fail_closed_with_limit_and_zero_token_no_request(client, monkeypatch):
    settings = client.app.state.settings
    settings.deepseek_api_key = SecretStr("test")
    settings.agent_token_budget = 0
    settings.agent_max_parallel = 1
    zero = task(client, GOAL, model=True, data=DATA)
    usage = zero["snapshot"]["usage"]
    assert usage["limited"] and usage["calls"] == usage["tokens"] == 0 and usage["peak"] == 1
    settings.agent_max_nodes = 3
    failed = task(client, "帮研发技术类新员工申请一台12000元电脑")
    assert failed["state"] == "failed" and "最多 3" in failed["events"][-1]["summary"]
    assert not client.get("/business/tickets").json()


def test_resume_restores_expanded_plan_and_only_reruns_incomplete_nodes(client, monkeypatch):
    original = agents.report

    def fail(*args):
        raise agents.AnalysisError("模拟中断")

    monkeypatch.setattr(agents, "report", fail)
    interrupted = task(client, GOAL, data=DATA)
    assert interrupted["state"] == "failed" and interrupted["snapshot"]["plan"]["version"] == 2
    monkeypatch.setattr(agents, "report", original)
    resumed = task(client, "", interrupted, data=DATA, op="resume")
    assert resumed["state"] == "ready" and resumed["snapshot"]["plan"]["version"] == 2
    assert not any(e["node"] == "replan" for e in resumed["events"])
    for key in ("plan", "left", "right", "risk", "cost_check", "order_check"):
        assert done(resumed, key)["reused"]
    assert not done(resumed, "report").get("reused")
    validate_sequence(resumed)


def test_scheduler_unlocks_downstream_before_slowest_sibling():
    async def check():
        unlocked = asyncio.Event()
        limits = Limits(parallel=2, node_timeout=1, timeout=2)
        nodes = [
            Node("slow", "policy"),
            Node("fast", "guide"),
            Node("next", "risk", ("fast",)),
            Node("last", "review", ("slow", "next")),
        ]
        plan = Plan(validate(nodes, limits), "test", "test", limits)
        budget = Budget(limits)

        async def worker(node):
            if node.id == "slow":
                await unlocked.wait()
            if node.id == "next":
                unlocked.set()
            return node.id

        events = [
            (n.id, value)
            async for n, value in schedule(plan, worker, budget, asyncio.get_running_loop().time() + 2)
        ]
        assert events.index(("next", None)) < events.index(("slow", "slow"))
        assert events[-1] == ("last", "last") and budget.peak == 2

    asyncio.run(check())
    with pytest.raises(PlanError, match="层级"):
        validate([Node("a", "metric"), Node("b", "risk", ("a",))], Limits(depth=1))


def test_timeout_cancels_peers_and_never_opens_confirmation(client, monkeypatch):
    settings = client.app.state.settings
    settings.agent_node_timeout = 0.08
    cancelled = []

    async def hang(*args):
        try:
            await asyncio.sleep(5)
        finally:
            cancelled.append(True)

    monkeypatch.setattr(agents, "metric_agent", hang)
    result = task(client, GOAL, data=DATA)
    assert result["state"] == "failed" and "超时" in result["events"][-1]["summary"]
    assert len(cancelled) == 2
    assert not any(e["node"] in {"review", "human"} for e in result["events"])


def test_rank_and_filters_are_validated_before_reuse(client):
    initial = task(client, "按区域找出毛利率最低的区域", data=DATA)
    assert "华东最低" in done(initial, "answer")["summary"]
    changed = task(client, "毛利率最高的区域", initial, data=DATA)
    assert "华南最高" in done(changed, "answer")["summary"]
    assert not done(changed, "left").get("reused")
    region = task(client, "华东地区各部门销售额", data=DATA)
    assert done(region, "left")["data"]["group_by"] == "部门"
    assert done(region, "left")["data"]["total"] == 2000
    unknown = task(client, "只看火星大区的销售额", data=DATA)
    assert unknown["state"] == "failed"
    assert "筛选" in unknown["events"][-1]["summary"]
    ranked = task(client, GOAL, data=DATA)
    assert done(ranked, "risk")["summary"] in done(ranked, "review")["summary"]


def test_token_budget_reservation_and_cancellation_cannot_overspend():
    budget = Budget(Limits(tokens=500))
    assert budget.reserve(400)
    assert not budget.reserve(101)
    budget.settle(400, 85)
    assert budget.reserve(415)
    budget.settle(415, None)
    assert budget.spent == 500 and budget.estimated == 415 and not budget.reserved
    assert not budget.reserve(1)


def test_bad_plan_cannot_bypass_mandatory_review_or_submit(client, monkeypatch):
    fake_cloud(client, monkeypatch, [{"id": "p", "agent": "policy"}, {"id": "g", "agent": "guide"}])
    state = task(client, "研发技术类新员工入职，申领预算12500元的电脑", model=True)
    assert state["state"] == "ready" and state["snapshot"]["plan"]["source"] == "本地规则"
    assert "复核" in done(state, "plan")["notice"] and done(state, "review")["data"]["draft"]
    assert not client.get("/business/tickets").json()


def test_overall_deadline_expires_with_no_confirmation(client, monkeypatch):
    settings = client.app.state.settings
    settings.agent_run_timeout = 0.12
    settings.agent_node_timeout = 3

    async def slow(*args):
        await asyncio.sleep(4)

    monkeypatch.setattr(agents, "metric_agent", slow)
    failed = task(client, GOAL, data=DATA)
    assert failed["state"] == "failed" and "本轮协作已超时" in failed["events"][-1]["summary"].replace(
        "协作超时", "协作已超时"
    )
    assert not client.get("/business/tickets").json()


def test_change_scope_recomputes_diagnosis_but_preserves_requested_report(client):
    original = task(client, GOAL, data=DATA)
    narrowed = task(client, "只看华东", original, data=DATA)
    assert done(narrowed, "risk")["data"]["flag_count"] == 0
    assert not any(e["node"] == "replan" for e in narrowed["events"])
    assert "建议回查差异组" not in str(done(narrowed, "report")["data"]["lines"])
    assert not any(e.get("reused") for e in narrowed["events"])
    one = task(client, "换成只看订单数", narrowed, data=DATA)
    assert one["state"] == "answered" and done(one, "left")["data"]["total"] == 2


def test_resume_remembers_a_completed_no_expansion_decision(client, monkeypatch):
    proposal = agents.build_plan(
        "经营分析", GOAL, agents.Decision(client.app.state.settings, False), Limits()
    )
    specs = [
        {k: v for k, v in n.public().items() if k in ("id", "params", "depends_on", "agent")}
        for n in proposal.nodes
    ]
    calls = fake_cloud(client, monkeypatch, specs, "不追加")
    original = agents.report

    def fail(*args):
        raise agents.AnalysisError("模拟生成中断")

    monkeypatch.setattr(agents, "report", fail)
    interrupted = task(client, GOAL, model=True, data=DATA)
    assert interrupted["state"] == "failed" and "未追加" in done(interrupted, "replan")["summary"]
    prior = len(calls)
    monkeypatch.setattr(agents, "report", original)
    resumed = task(client, "", interrupted, op="resume", model=True, data=DATA)
    assert done(resumed, "replan")["reused"] and resumed["snapshot"]["plan"]["version"] == 1
    assert resumed["state"] == "ready"
    assert len(calls) == prior + 1  # 仅重做最终复核。


EXPLORE = "分析一下各区域的毛利率。"
ONE = [{"id": "m", "agent": "metric", "params": {"metric": "毛利率"}}]
LOSS = DATA.replace(b"500,300", b"500,520")


def test_observed_gap_extends_readonly_task_and_rechecks_only_affected_rows(client):
    state = task(client, EXPLORE, data=DATA)
    start, finish = done(state, "plan")["graph"], state["snapshot"]["plan"]
    assert start["count"] == 2 and start["version"] == 1 and not start["changes"]
    assert finish["version"] == 2 and finish["count"] == 5 and not finish["handoff"]
    (change,) = finish["changes"]
    assert change["added"] == ["cost_check", "order_check", "risk"]
    assert change["trigger"] == "left" and [change["before"], change["after"]] == [2, 5]
    assert change["links"] == [
        ["left", "cost_check"],
        ["left", "order_check"],
        ["left", "risk"],
        ["cost_check", "risk"],
        ["order_check", "risk"],
    ]
    first = change["signal"]["focus"]
    assert first == {"label": "华东", "count": 2, "value": 15, "baseline": 50, "gap": 35}
    assert change["signal"] == done(state, "left")["observation"] == done(state, "replan")["signal"]
    assert done(state, "replan")["outcome"] == "expanded"
    assert done(state, "cost_check")["data"]["profit"] == 300
    assert done(state, "order_check")["data"]["count"] == done(state, "risk")["data"]["verified_count"] == 2
    assert state["state"] == "answered" and "rows" not in json.dumps(state)
    answer = done(state, "answer")["data"]
    assert answer["readonly"] and "draft" not in answer
    assert all(s in answer["summary"] for s in ("华东", "35 个百分点", "300.00 元", "不能据此认定原因"))
    assert not any(e["node"] in ("review", "human") for e in state["events"])
    assert not client.get("/business/tickets").json()
    validate_sequence(state)


@pytest.mark.parametrize(
    "goal",
    [
        "按区域统计毛利率",
        "分析一下各区域毛利率，只要数字",
        "分析哪个区域毛利率最低",
        "分析一下各区域的毛利率，不要分析异常",
        "分析各区域毛利率，不用核查成本",
        "分析各区域毛利率，不要排查异常",
        "分析各区域毛利率，别展开",
        "分析一下华东区域毛利率",
        "分析一下整体毛利率",
        "分析一下总体毛利率",
        "分析各区域的毛利率，不要分析成本和订单",
        "分析各区域的毛利率，别新增智能体",
        "分析各区域的毛利率，不用增加节点",
        "分析各区域的毛利率，不要进一步的成本核查",
        "只分析各区域的毛利率",
        "解读各区域毛利率，不要额外调用智能体",
    ],
)
def test_lookup_or_explicit_opt_out_never_adds_investigators(client, goal):
    state = task(client, goal, data=DATA)
    assert state["state"] == "answered" and state["snapshot"]["plan"]["count"] == 2
    assert "observation" not in done(state, "left")
    assert not any(e["node"] == "replan" for e in state["events"])


def test_followup_can_cancel_checks_and_report_or_switch_to_overall(client):
    initial = task(client, "分析各区域毛利率，排查异常并生成报告", data=DATA)
    assert initial["state"] == "ready"
    narrowed = task(client, "不要排查异常，也不要生成报告", initial, data=DATA)
    assert narrowed["state"] == "answered" and narrowed["snapshot"]["plan"]["count"] == 2
    assert done(narrowed, "left")["reused"] and not narrowed["snapshot"]["intent"]["secondary"]
    overall = task(client, "再分析一下总体", narrowed, data=DATA)
    assert done(overall, "left")["data"]["group_by"] == "合计"
    assert overall["state"] == "answered" and overall["snapshot"]["plan"]["count"] == 2


def test_model_may_not_preempt_analytics_or_reintroduce_excluded_report(client, monkeypatch):
    proposal = [
        *ONE,
        {"id": "r", "agent": "risk", "depends_on": ["m"]},
        {"id": "a", "agent": "report", "depends_on": ["r"]},
        {"id": "q", "agent": "review", "depends_on": ["a"]},
    ]
    calls = fake_cloud(client, monkeypatch, proposal, "同时核对")
    state = task(client, "解读各区域毛利率，不要展开，不用生成报告", data=DATA, model=True)
    assert state["state"] == "answered" and len(calls) == 2
    assert done(state, "plan")["notice"] and state["snapshot"]["plan"]["count"] == 2
    assert not any(e["node"] in {"risk", "report", "human", "replan"} for e in state["events"])


def test_real_sample_signal_scope_and_followup_preserve_intent_and_reuse(client):
    all_months = task(client, EXPLORE)
    assert all_months["state"] == "answered"
    assert done(all_months, "left")["observation"]["focus"]["gap"] == 1.45
    assert not any(e["node"] == "replan" for e in all_months["events"])
    may = task(client, "改成2026年5月", all_months)
    assert done(may, "left")["data"]["count"] == 8
    assert done(may, "risk")["data"]["focus"]["gap"] == 22.19
    assert done(may, "order_check")["data"]["count"] == 2
    assert not done(may, "left").get("reused")
    again = task(client, "继续分析2026年5月各区域毛利率", may)
    assert all(done(again, k).get("reused") for k in ("left", "order_check", "cost_check", "risk"))
    lookup = task(client, "只查2026年5月各区域毛利率", again)
    assert done(lookup, "left")["reused"] and "observation" not in done(lookup, "left")
    assert lookup["snapshot"]["plan"]["count"] == 2 and "核查线" not in done(lookup, "answer")["summary"]


def test_proactive_additions_join_report_before_mandatory_review(client):
    result = task(client, "分析各区域的订单数和毛利率并生成报告", data=DATA)
    assert result["state"] == "ready" and result["snapshot"]["plan"]["handoff"]
    assert done(result, "replan")["trigger"] == "right"
    assert done(result, "risk")["summary"] in done(result, "report")["data"]["lines"]
    assert "不能据此认定原因" in done(result, "review")["data"]["draft"]["description"]
    assert result["events"][-1]["node"] == "human"
    validate_sequence(result)


def test_model_can_add_order_first_then_cost_and_never_sees_csv(client, monkeypatch):
    calls = fake_cloud(client, monkeypatch, ONE, "订单核对")
    result = task(client, EXPLORE, data=LOSS, model=True)
    assert result["state"] == "answered"
    graph = result["snapshot"]["plan"]
    assert [c["added"] for c in graph["changes"]] == [["order_check", "risk"], ["cost_check"]]
    assert [c["signal"]["kind"] for c in graph["changes"]] == ["margin_gap", "loss_orders"]
    assert graph["changes"][1]["links"] == [["order_check", "cost_check"], ["cost_check", "risk"]]
    assert graph["nodes"][-1]["depends_on"] == ["left", "order_check", "cost_check"]
    assert graph["version"] == 3 and len(calls) == 4
    assert "华东" not in json.dumps(calls, ensure_ascii=False) and "华南" not in json.dumps(
        calls, ensure_ascii=False
    )
    assert done(result, "order_check")["data"]["losses"] == 1
    assert result["snapshot"]["usage"]["tokens"] == 300
    validate_sequence(result)


def test_two_signals_share_one_replan_allowance(client, monkeypatch):
    client.app.state.settings.agent_max_replans = 1
    calls = fake_cloud(client, monkeypatch, ONE, "订单核对")
    state = task(client, EXPLORE, data=LOSS, model=True)
    assert state["state"] == "answered" and len(calls) == 3
    assert done(state, "order_check")["data"]["losses"] == 1
    assert done(state, "risk")["data"]["verified_count"] == 2
    assert [c["added"] for c in state["snapshot"]["plan"]["changes"]] == [["order_check", "risk"]]
    assert [e["node"] for e in state["events"] if e["node"] == "cost_check"] == []
    validate_sequence(state)


def test_model_may_decline_and_still_report_signal_without_attributing_it(client, monkeypatch):
    calls = fake_cloud(client, monkeypatch, ONE)
    result = task(client, EXPLORE, data=LOSS, model=True)
    assert len(calls) == 3 and done(result, "replan")["outcome"] == "declined"
    assert result["snapshot"]["plan"]["count"] == 2
    assert "差异仅作线索" in done(result, "answer")["summary"]
    assert not result["snapshot"]["plan"]["changes"]


@pytest.mark.parametrize(
    ("setting", "value"), [("agent_max_depth", 2), ("agent_max_nodes", 3), ("agent_max_replans", 0)]
)
def test_no_model_spend_for_unavailable_patch(client, monkeypatch, setting, value):
    setattr(client.app.state.settings, setting, value)
    calls = fake_cloud(client, monkeypatch, ONE, "同时核对")
    result = task(client, EXPLORE, data=LOSS, model=True)
    assert result["state"] == "answered" and len(calls) == 2
    if value:
        assert done(result, "replan")["outcome"] == "limited" and not done(result, "replan")["called"]
    else:
        assert not any(e["node"] == "replan" for e in result["events"])
    assert result["snapshot"]["plan"]["count"] == 2
    assert result["snapshot"]["usage"]["calls"] == 2


def test_allow_one_check_when_only_two_slots_left_and_respect_budget(client, monkeypatch):
    settings = client.app.state.settings
    settings.agent_max_nodes = 4
    settings.agent_token_budget = 0
    settings.deepseek_api_key = SecretStr("test")
    result = task(client, EXPLORE, data=LOSS, model=True)
    assert result["snapshot"]["plan"]["changes"][0]["added"] == ["cost_check", "risk"]
    usage = result["snapshot"]["usage"]
    assert usage["calls"] == usage["tokens"] == usage["blocked"] == 0 and usage["limited"]
    assert "预算不足" in done(result, "replan")["notice"]
    validate_sequence(result)


def test_new_graph_resumes_both_revisions_without_replanning_or_losing_dependencies(client, monkeypatch):
    original = agents.conclusion
    calls = fake_cloud(client, monkeypatch, ONE, "订单核对")

    def fail(*args):
        raise agents.AnalysisError("模拟核查后中断")

    monkeypatch.setattr(agents, "conclusion", fail)
    interrupted = task(client, EXPLORE, data=LOSS, model=True)
    assert interrupted["state"] == "failed" and len(calls) == 4
    monkeypatch.setattr(agents, "conclusion", original)
    resumed = task(client, "", interrupted, data=LOSS, op="resume", model=True)
    assert resumed["state"] == "answered" and len(calls) == 4
    assert resumed["snapshot"]["plan"]["changes"] == interrupted["snapshot"]["plan"]["changes"]
    assert not any(e["node"] == "replan" for e in resumed["events"])
    assert all(done(resumed, k).get("reused") for k in ("plan", "left", "order_check", "cost_check"))
    assert not done(resumed, "risk").get("reused")
    assert resumed["snapshot"]["usage"]["calls"] == 0
    validate_sequence(resumed)


def test_stale_signal_on_resume_does_not_run_check_or_create_draft(client, monkeypatch):
    def fail(*args):
        raise agents.AnalysisError("模拟汇总前中断")

    monkeypatch.setattr(agents, "conclusion", fail)
    interrupted = task(client, EXPLORE, data=DATA)
    client.app.state.settings.agent_margin_gap_pp = 50
    resumed = task(client, "", interrupted, data=DATA, op="resume")
    assert resumed["state"] == "failed" and "核查线" in resumed["events"][-1]["summary"]
    assert not any(e["node"] in {"order_check", "cost_check", "human", "answer"} for e in resumed["events"])


def test_existing_breaker_opens_during_metric_and_blocks_replanner_only(client, monkeypatch):
    state = client.app.state
    state.settings.deepseek_api_key = SecretStr("fake")
    requests = []

    async def cloud(self, request, **kwargs):
        requests.append(request)
        if len(requests) == 1:
            content = json.dumps({"业务": "经营分析", "tasks": ONE}, ensure_ascii=False)
            choice = {"message": {"content": content}, "finish_reason": "stop"}
            return httpx.Response(
                200, request=request, json={"choices": [choice], "usage": {"total_tokens": 35}}
            )
        if len(requests) == 2:
            return httpx.Response(429, request=request, headers={"Retry-After": "300"})
        pytest.fail("熔断后不得请求模型")

    monkeypatch.setattr(httpx.AsyncClient, "send", cloud)
    result = task(client, EXPLORE, data=DATA, model=True)
    change = done(result, "replan")
    assert result["state"] == "answered" and change["outcome"] == "expanded"
    assert change["blocked"] and not change["called"] and "熔断" in change["notice"]
    assert change["engine"] == "本地规则" and change["tokens"] == 0
    usage = result["snapshot"]["usage"]
    assert usage["calls"] == len(requests) == 2 and usage["blocked"] == 1
    assert usage["tokens"] == usage["estimated"] + 35
    assert done(result, "left")["usage"]["tokens"] == usage["tokens"]
    status = client.get("/health/deepseek").json()
    assert status["state"] == "open" and status["blocked_total"] == 1 and status["last_failure"] == "http_429"
    second = task(client, EXPLORE, data=DATA, model=True)
    assert second["state"] == "answered" and second["snapshot"]["usage"]["blocked"] == 3
    assert second["snapshot"]["usage"]["calls"] == second["snapshot"]["usage"]["tokens"] == 0
    assert client.get("/health/deepseek").json()["blocked_total"] == 4
    assert not client.get("/business/tickets").json()
