"""DeepSeek 智能体协作。模型只选择白名单行动，业务结果来自只读工具，提交工单需另行确认。"""

import asyncio
import json
import re
from contextlib import aclosing
from hashlib import sha256
from time import perf_counter
from uuid import uuid4

from knowledge_qa.business.analytics import AnalysisError, SharedOrders
from knowledge_qa.business.guides import (
    FORMS,
    GuideInput,
    PolicyUnavailable,
    generate_guide,
)
from knowledge_qa.business.tickets import triage
from knowledge_qa.core.deepseek_circuit import DeepSeekCircuit

from .decision import Decision
from .insights import analysis_review, diagnose, report, verify_scope
from .intents import Clarify, interpret, route_hint
from .long_memory import RecallUse
from .planning import (
    CHECKS,
    Budget,
    Limits,
    build_plan,
    normalized,
)
from .scheduler import deadline, graph_snapshot, schedule
from .signals import conclusion, expand, observe, trigger_signal

SCENARIOS = {form.title: form for form in FORMS}
ROUTES = ["经营分析", *SCENARIOS, "服务咨询"]


def route_options(route):
    # 让模型核对候选业务，第一项是已识别的本机结果。冲突时丢弃模型计划。
    return [route, *(name for name in ROUTES if name != route)]


async def plan(decision, goal, hint):
    result = await decision.choose(
        "你是调度智能体。销售额、订单、毛利有关的任务属于经营分析。申请电脑属于设备申领。故障和维修属于服务咨询。选择主要业务，忽略最后的转工单动作",
        goal,
        {"业务": route_options(hint)},
        {"业务": hint},
    )
    route = result["业务"]
    if route != hint:
        decision.reject_plan(f"模型建议{route}，按明确业务词改为{hint}。")
        route = hint
    return route


def fields_from_goal(form, goal):
    """只接收原文明确给出的值；未提及的必填条件交给人补齐。"""
    fields, missing = {}, []
    for field in form.fields:
        found = [v for v in field.options if v in goal]
        if field.key == "days":
            found = re.findall(r"(?<![\d.\-])([1-9]\d{0,3})\s*天", goal)
        if field.key == "amount":
            found = re.findall(r"(?<![\d.\-])([1-9]\d*(?:\.\d{1,2})?)\s*元", goal.replace(",", ""))
        if len(set(found)) == 1:
            fields[field.key] = found[0]
        elif field.required:
            missing.append(field.label)
    return fields, missing


async def metric_agent(decision, goal, content, index):
    metric = content.metrics[index]
    group = content.scope.group_by
    selected = await decision.choose(
        f"你是{metric}分析员。核对当前分工，选择要突出的结果。只在同一订单范围内汇总。",
        goal,
        {"指标": [metric], "分组": [group], "重点": ["合计", "高值组", "低值组"]},
        {"指标": metric, "分组": group, "重点": "合计"},
    )
    data = await asyncio.to_thread(content.compute, metric)
    label = selected["重点"]
    if label != "合计" and len(data["groups"]) > 1:
        edge = (min if label == "低值组" else max)(g["value"] for g in data["groups"])
        data["focus"] = [g["label"] for g in data["groups"] if g["value"] == edge]
    return {"tool": f"订单聚合 · 按{group}统计{metric}", "summary": data["summary"], "data": data}


async def policy_agent(decision, goal):
    # 可供检索的改写仅来自已经确认的事项，保留原问题并优先采用直接命中的条款。
    suggestion = await asyncio.to_thread(triage, goal)
    topics = ["原问题", "设备申请", "出差申请", "报销提交时间"]
    route = route_hint(goal)
    rewrite = {"设备申领": "设备申请", "差旅申请": "出差申请", "费用报销": "报销提交时间"}.get(route)
    selected = await decision.choose(
        "你是制度检索员。选择要查询的相关条款，其他问题保持原问题",
        goal,
        {"检索": topics},
        {"检索": rewrite or "原问题"},
    )
    if rewrite and (selected["检索"] == rewrite or not suggestion.sources):
        extra = await asyncio.to_thread(triage, rewrite)
        if not suggestion.sources:
            suggestion = extra
        else:
            suggestion.sources.extend(source for source in extra.sources if source not in suggestion.sources)
    return {"tool": "模拟制度 · 原文定位", "summary": suggestion.answer, "data": suggestion.model_dump()}


async def service_agent(decision, goal):
    suggestion = await asyncio.to_thread(triage, goal)
    choice = await decision.choose(
        "你是工单分派员。设备报修归行政，网络账号归 IT，票据归财务，不明确转综合服务台",
        goal,
        {"部门": ["综合服务台", "IT", "行政", "人事", "财务"]},
        {"部门": suggestion.department},
    )
    team = suggestion.department if suggestion.department != "综合服务台" else choice["部门"]
    return {
        "tool": "服务台 · 部门匹配",
        "summary": f"建议由{team}处理，等待确认。",
        "data": {"department": team},
    }


async def guide_agent(decision, goal, route, values=None):
    form = SCENARIOS[route]
    if values is None:
        fields, missing = fields_from_goal(form, goal)
    else:
        fields = values.copy()
        missing = [f.label for f in form.fields if f.required and not fields.get(f.key)]
    data = {"scenario": form.id, "values": fields, "missing": missing}
    if missing:
        return {"tool": "表单 · 必填项检查", "summary": "待补充" + "、".join(missing) + "。", "data": data}
    guide = await asyncio.to_thread(generate_guide, GuideInput(scenario=form.id, values=fields))
    choice = await decision.choose(
        "你是办事专员。选择用户最关心的内容",
        goal,
        {"优先展示": ["办理步骤", "所需材料", "申请草稿"]},
        {"优先展示": "办理步骤"},
    )
    data.update(guide.model_dump(), focus=choice["优先展示"])
    return {"tool": route + " · 条件匹配", "summary": guide.summary, "data": data}


def outputs_by_role(graph, results):
    return {(n.metric or n.agent): results[n.id] for n in graph.nodes if n.id in results}


def evidence(graph, results):
    metrics = [results[n.id]["data"] for n in graph.nodes if n.metric and n.id in results]
    findings = [results["risk"]["summary"]] if "risk" in results else []
    if not findings:
        findings.extend(
            obs["summary"] + "未追加核查，差异仅作线索。"
            for output in results.values()
            if (obs := output.get("observation")) and obs["flag_count"]
        )
    findings.extend(results[n.id]["summary"] for n in graph.nodes if n.agent in CHECKS and n.id in results)
    return metrics, findings


async def review(decision, goal, route, graph, results):
    outputs = outputs_by_role(graph, results)
    if route == "经营分析":
        metrics, findings = evidence(graph, results)
        summary, title, detail, choices = await asyncio.to_thread(analysis_review, goal, metrics, findings)
        department = "财务"
        # 自定义分组名、订单行和汇总值均不发给模型。
        context = "已核对相同样本、分组与筛选范围。指标：" + "、".join(graph.metrics)
    else:
        context = "\n".join(r["summary"] for r in outputs.values())
        if route == "服务咨询":
            source = outputs["policy"]["data"]
            department = (
                source["department"]
                if source["sources"] or "service" not in outputs
                else outputs["service"]["data"]["department"]
            )
            summary, title = source["answer"], source["title"]
            detail = summary
            choices = ["请核实问题并反馈处理进度", "请补充适用制度和办理要求"]
        else:
            guide = outputs["guide"]["data"]
            if guide["missing"]:
                return {"summary": outputs["guide"]["summary"], "missing": guide["missing"], "route": route}
            department = "行政" if route == "设备申领" else "财务"
            if guide.get("readonly"):
                return {"route": route, "summary": guide["summary"], "readonly": True}
            title, summary, detail = guide["title"], guide["summary"], guide["draft"]
            choices = ["请确认审批路径", "请核对所需材料", "请核实办理时限"]
    action = await decision.choose(
        "你是复核专员，结合已通过校验的分支结果选择下一步，不做最终审批",
        goal + "\n" + context,
        {"建议": choices},
        {"建议": choices[0]},
    )
    return {
        "route": route,
        "summary": summary,
        "action": action["建议"],
        "draft": {
            "title": title,
            "department": department,
            "description": f"{goal}\n\n{detail}\n\n{action['建议']}。"[:4000],
        },
    }


NOTE_AGENTS = {"guide", "metric", "review"}


def input_signature(node, goal, execution, orders, keys):
    """指纹只在同任务内匹配。指标顺序改变仍可复用，任意上游条件变化都使下游失效。"""
    snapshot = execution.snapshot
    scope = [node.agent, node.metric, snapshot["route"], snapshot["policy"], [keys[d] for d in node.deps]]
    if node.agent in NOTE_AGENTS and snapshot.get("use_model") and snapshot.get("recall"):
        hits = snapshot["recall"]["hits"]
        _, authorized = execution.notebook.payload(hits)
        if authorized:
            scope.append([(h["id"], h["version"]) for h in hits if h["id"] in authorized])
    if node.agent == "policy":
        scope.append(execution.policy_query)
    elif node.agent == "guide":
        scope.extend(
            [
                execution.fields,
                snapshot["preferences"],
                snapshot["overrides"],
                snapshot.get("lodging"),
                snapshot.get("nights"),
                snapshot.get("inquiry"),
            ]
        )
    elif orders:
        scope.append(orders.scope.model_dump(exclude={"metric"}))
        if node.metric:
            scope.append(node.metric in orders.lowest)
    else:
        scope.append(goal)
    return sha256(json.dumps(scope, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


async def run_node(node, decision, graph, goal, route, orders, execution, results, cached):
    if cached:
        decision.engine = "复用检查点"
        if node.metric:
            # 仅保存汇总，回放不含行。使用相同输入复算明细以供本次核对。
            data = await asyncio.to_thread(orders.compute, node.metric)
            if any(data[k] != cached["data"][k] for k in ("context", "groups", "count", "total")):
                raise AnalysisError("指标口径已变更，请重新运行分析。")
            cached["data"]["rows"] = data["rows"]
        return cached
    if node.agent == "metric":
        return await metric_agent(decision, goal, orders, graph.metrics.index(node.metric))
    if node.agent == "policy":
        return await policy_agent(decision, execution.policy_query if execution else goal)
    if node.agent == "guide":
        output = await guide_agent(decision, goal, route, execution.fields if execution else None)
        if execution:
            execution.enrich_guide(output)
        return output
    if node.agent == "service":
        return await service_agent(decision, goal)
    if node.agent == "review":
        if execution:
            await asyncio.to_thread(execution.validate, outputs_by_role(graph, results))
        answer = await review(decision, goal, route, graph, results)
        if execution:
            execution.finalize(answer)
        return {"tool": "交叉核对 · 行动建议", "summary": answer["summary"], "data": answer}
    decision.engine = "本机工具"
    anchor = graph.observation_node
    if node.agent == "risk":
        if anchor:
            return conclusion(results[anchor]["observation"], [results[d] for d in node.deps if d in CHECKS])
        return await asyncio.to_thread(diagnose, [results[d]["data"] for d in node.deps])
    if node.agent in CHECKS:
        risk = results[anchor]["observation"] if anchor else results["risk"]["data"]
        source = outputs_by_role(graph, results)[risk["metric_name"]]["data"]
        return await asyncio.to_thread(verify_scope, node.agent, source, risk)
    if node.agent == "report":
        flagged = results.get("risk", {}).get("data", {}).get("flag_count", 0)
        return await asyncio.to_thread(report, *evidence(graph, results), flagged)
    raise AnalysisError("找不到已授权的执行工具。")


def readonly_answer(route, graph, results):
    first = next(iter(results.values()))
    summary = first["summary"]
    if graph.observation_node:
        _, findings = evidence(graph, results)
        summary += "\n" + "\n".join(findings)
    elif (signal := first.get("observation")) and signal["flag_count"]:
        summary += "\n" + signal["summary"] + "未追加核查，差异仅作线索。"
    return {"route": route, "summary": summary, "readonly": True}


async def collaborate(settings, goal, content=None, use_model=True, *, execution=None, circuit=None):
    """单次运行持有预算、已校验的 DAG、局部结果和检查点，写入操作始终在人工确认接口。"""
    start = perf_counter()
    run_id = execution.id if execution else uuid4().hex
    active = {}
    limits = Limits.read(settings)
    circuit = circuit or DeepSeekCircuit(settings)
    budget = Budget(limits)
    end = asyncio.get_running_loop().time() + limits.timeout
    results = {}
    signatures = {}
    checkpoints = {}

    def event(node, state, **payload):
        now = round((perf_counter() - start) * 1000)
        if state == "running":
            active[node] = now
        elif node in active:
            payload["duration"] = now - active.pop(node)
        return dict(run=run_id, node=node, state=state, elapsed=now, usage=budget.summary(), **payload)

    def done(node, decision, **payload):
        if decision.note_use:
            payload["recall"] = decision.note_use.trace
            if decision.tokens:
                payload["recall"]["total_tokens"] = decision.tokens
        return event(
            node,
            "done",
            engine=decision.engine,
            notice=decision.notice,
            choice=decision.choice,
            tokens=decision.tokens,
            called=decision.called,
            blocked=decision.blocked,
            **payload,
        )

    async def worker(node):
        decision = Decision(settings, use_model, budget, circuit=circuit)
        if execution and node.agent in NOTE_AGENTS and execution.snapshot.get("recall"):
            decision.note_use = RecallUse(execution.notebook, execution.snapshot["recall"]["hits"])
        output = await run_node(
            node, decision, graph, goal, route, orders, execution, results, checkpoints.get(node.id)
        )
        if node.id == watched:
            signal = await asyncio.to_thread(observe, output["data"], limits.margin_gap_pp)
            if graph.observation_node and (not signal or signal != graph.changes[0].get("signal")):
                raise AnalysisError("差异证据或核查线已变化，请按当前条件重新分析。")
            if signal:
                output["observation"] = signal
        if any(c["trigger"] == node.id for c in graph.changes) and (
            (node.id == "order_check" and not output["data"]["losses"])
            or (node.id == "risk" and not output["data"]["flag_count"])
        ):
            raise AnalysisError("扩图依据已经变化，请重新分析。")
        return decision, output

    try:
        planner = Decision(settings, use_model, budget, planning=True, circuit=circuit)
        yield event("plan", "running", input=goal)
        async with deadline(end, limits.node_timeout, "任务规划"):
            previous = None
            if execution:
                route = await execution.route(planner)
                goal = execution.snapshot["goal"]
                if execution.operation == "resume":
                    previous = execution.snapshot.get("plan")
            else:
                try:
                    reading = interpret(goal, attached=content is not None)
                except Clarify as question:
                    await question.suggest(settings, use_model, goal, circuit=circuit, budget=budget)
                    yield event("plan", "waiting", summary=str(question), clarification=question.info)
                    return
                goal = reading.text
                route = await plan(planner, goal, reading.route)
            if content is not None and route != "经营分析":
                raise AnalysisError("订单表仅用于经营分析，请移除附件或改问经营指标。")
            graph = build_plan(route, goal, planner, limits, previous)
            orders = (
                await asyncio.to_thread(SharedOrders.read, content, normalized(goal), graph.metrics)
                if route == "经营分析"
                else None
            )
            if orders and execution and execution.snapshot["dataset"] != orders.scope.dataset:
                raise AnalysisError("订单表发生变化，请重新选择。")
        watched = graph.observation_node or graph.watch(goal)
        plan_view = graph_snapshot(graph)
        if execution and execution.snapshot.get("inquiry") and not execution.snapshot["missing"]:
            plan_view["handoff"] = False
        roles = [n.title for n in graph.nodes if n.agent != "review"]
        description = f"{route} · {1 + len(graph.nodes)} 个智能体，" + "、".join(roles)
        yield done(
            "plan",
            planner,
            agent="plan",
            summary=description,
            tool="规划与依赖校验",
            roles=roles,
            route=route,
            graph=plan_view,
            intent=execution.snapshot.get("intent")
            if execution
            else reading.describe("message", {"goal": goal}),
        )
        async with aclosing(schedule(graph, worker, budget, end, execution=execution)) as stream:
            async for node, pair in stream:
                key = node.id
                if pair is None:
                    if execution:
                        sig = input_signature(node, goal, execution, orders, signatures)
                        signatures[key] = sig
                        checkpoints[key] = execution.reuse(node, sig)
                    inputs = execution.policy_query if execution and node.agent == "policy" else goal
                    if node.deps:
                        inputs = "\n".join(results[k]["summary"] for k in node.deps)
                    yield event(key, "running", agent=node.agent, input=inputs, plan_version=graph.revision)
                    continue
                decision, output = pair
                results[key] = output
                visible = output
                if orders and node.metric and (execution or key != "left"):
                    visible = {**output, "data": {k: v for k, v in output["data"].items() if k != "rows"}}
                signature = signatures.get(key)
                if execution:
                    # 下游需要同时匹配前置节点的输入和实际产出。同样的请求也可能得到不同的工具结果。
                    signatures[key] = sha256(
                        json.dumps([signature, visible], ensure_ascii=False, sort_keys=True).encode()
                    ).hexdigest()
                yield done(
                    key,
                    decision,
                    agent=node.agent,
                    signature=signature,
                    plan_version=graph.revision,
                    **visible,
                )
                signal = trigger_signal(graph, goal, node, results)
                if signal and graph.revision <= limits.replans:
                    dec = Decision(settings, use_model, budget, circuit=circuit)
                    prior = execution.prior_decision(key, graph, signal) if execution else None
                    yield event(
                        "replan", "running", input=signal["summary"], trigger=key, plan_version=graph.revision
                    )
                    if prior:
                        dec.engine = "复用检查点"
                        reason, outcome = prior["summary"], prior["outcome"]
                    else:
                        async with deadline(end, limits.node_timeout, "重新规划"):
                            reason, outcome = await expand(graph, dec, signal, key)
                    yield done(
                        "replan",
                        dec,
                        summary=reason,
                        trigger=key,
                        signal=signal,
                        outcome=outcome,
                        tool="检查额度和只读权限",
                        graph=graph_snapshot(graph),
                        plan_version=graph.revision,
                    )
        if (
            execution
            and execution.snapshot.get("inquiry")
            and "review" in results
            and not results["review"]["data"].get("missing")
        ):
            result = results["review"]["data"]
            yield event("answer", "done", summary=result["summary"], data=result)
        elif "review" not in results:
            if execution:
                async with deadline(end, limits.node_timeout, "结果校验"):
                    await asyncio.to_thread(execution.validate, outputs_by_role(graph, results))
            answer = readonly_answer(route, graph, results)
            yield event("answer", "done", summary=answer["summary"], data=answer)
        else:
            result = results["review"]["data"]
            yield event(
                "human",
                "waiting",
                summary="补齐条件后再生成申请" if result.get("missing") else "请核对结果，工单尚未提交。",
            )
    except (AnalysisError, PolicyUnavailable, OSError, ValueError) as error:
        message = (
            str(error) if isinstance(error, AnalysisError) else "数据或制度校验失败，请核对文件和办理条件。"
        )
        yield event("run", "error", summary=message, stopped=list(active))
