"""受控审单图。强制保留原始检查，发现风险后可追加处置优先级分析，结论由人确认。"""

import asyncio
import sqlite3
from contextlib import aclosing
from dataclasses import dataclass
from time import perf_counter

from ..analytics import AnalysisError
from ..decision import Decision
from ..guides import PolicyUnavailable
from ..planning import Budget, Limits, PlanError, validate
from ..scheduler import graph_snapshot, schedule
from .checks import TYPES, Review, amounts, duplicates, field_check, policy_checks

ROLES = {
    "parse": "单据解析",
    "policy": "制度检索",
    "amount": "金额核算",
    "duplicate": "重复检查",
    "priority": "风险分级",
    "review": "合规复核",
}
BRANCHES = ("policy", "amount", "duplicate")
LABELS = {"duplicate": "重复单据", "parse": "关键字段", "amount": "金额一致性", "policy": "制度要求"}
ACTIONS = {
    "duplicate": "核对已通过的记录，避免重复入账",
    "parse": "对照原件补齐或修正字段",
    "amount": "重新核算金额，并核对申请明细",
    "policy": "核对制度要求，补充材料或调整申请",
}


@dataclass(frozen=True)
class AuditNode:
    id: str
    deps: tuple[str, ...] = ()

    @property
    def agent(self):
        return self.id

    @property
    def title(self):
        return ROLES[self.id]


class AuditPlan:
    def __init__(self, limits):
        self.limits = limits
        self.reason = ""
        self.nodes = self.build(False)

    def build(self, extra):
        nodes = [AuditNode("parse"), *(AuditNode(k, ("parse",)) for k in BRANCHES)]
        if extra:
            nodes.append(AuditNode("priority", BRANCHES))
        nodes.append(AuditNode("review", ("priority",) if extra else BRANCHES))
        return validate(nodes, self.limits, registry=ROLES, include_planner=False)

    def assess(self, failed):
        if not failed:
            return
        if self.limits.replans:
            try:
                self.nodes = self.build(True)
            except PlanError:
                pass
            else:
                self.reason = "发现" + "、".join(LABELS[k] for k in failed) + "问题，追加风险分级。"
                return
        self.reason = "受本轮预算限制，直接复核全部原始问题。"

    def public(self):
        return {
            "source": "审单规则",
            "count": len(self.nodes),
            "version": 1 + int(any(n.id == "priority" for n in self.nodes)),
            "reason": self.reason,
            "nodes": [{"id": n.id, "name": n.title, "depends_on": list(n.deps)} for n in self.nodes],
        }


def priority(steps, failed):
    """基于原始检查结果安排处置顺序，绝不修改或删除待核对项。"""
    first = failed[0]
    severity = (
        "优先排查"
        if first == "duplicate"
        else "先补齐字段"
        if first == "parse"
        else "待复算"
        if first == "amount"
        else "待补充依据"
    )
    count = sum(len(steps[key]["issues"]) for key in failed)
    return {
        "tool": "风险分类与处置排序",
        "level": severity,
        "order": failed.copy(),
        "summary": f"共 {count} 项待核对。{severity}，{ACTIONS[first]}。",
        "details": [f"{LABELS[key]} · {ACTIONS[key]}。" for key in failed],
        "issues": [],
    }


async def run_review(settings, store, document, request: Review, *, circuit):
    started = perf_counter()
    limits = Limits.read(settings)
    budget = Budget(limits)
    end = asyncio.get_running_loop().time() + limits.timeout
    operations, steps = {}, {}
    # 模型只看到固定类型与核对项类别，不见原文、备注、身份、编号和金额。
    context = f"单据类型为{TYPES[document['kind']]}，费用类型为{request.category}。"
    failed = []

    async def worker(node):
        key = node.id
        if key == "parse":
            return field_check(document, request), None
        if key == "policy":
            model = Decision(settings, request.use_model, budget, circuit=circuit)
            focus = "凭证要求"
            if document["kind"] != "contract":
                choice = await model.choose(
                    '你是制度检索员。选择一项应额外检索的条款，差旅侧重凭证。只返回形如 {"依据":"凭证要求"} 的 JSON。',
                    context,
                    {"依据": ["凭证要求", "审批路径", "金额复核"]},
                    {"依据": focus},
                )
                focus = choice["依据"]
            return await asyncio.to_thread(policy_checks, document, request, focus), model
        if key == "amount":
            return await asyncio.to_thread(amounts, document, request), None
        if key == "duplicate":
            return await asyncio.to_thread(duplicates, document, request, store), None
        if key == "priority":
            return priority(steps, failed), None

        issues = [issue for name in failed for issue in steps[name]["issues"]]
        order = steps.get("priority", {}).get("order", failed)
        choices = [ACTIONS[k] for k in order]
        if (
            failed == ["policy"]
            and request.category == "差旅住宿"
            and request.nights
            and request.grade
            and request.region
        ):
            choices.append("核对实际住宿夜数及指定酒店的例外审批材料")
        if not choices:
            choices = (
                ["请另行确认合同条款、签章和履约条件", "请核对签约方授权及付款计划"]
                if document["kind"] == "contract"
                else ["人工核对原件与业务事实", "人工确认凭证齐全及审批路径"]
            )
        if "duplicate" in failed:
            choices = [ACTIONS["duplicate"]]
        model = Decision(settings, request.use_model, budget, circuit=circuit)
        focus = await model.choose(
            "你是合规复核员，只选择核对建议，不能判定通过。重复风险优先。",
            context + "待核对项目为" + ("、".join(LABELS[k] for k in failed) or "无"),
            {"下一步": choices},
            {"下一步": choices[0]},
        )
        return {
            "tool": "核对各分支结论",
            "summary": issues[0] if issues else "已检查的项目未见异常。",
            "details": [focus["下一步"]],
            "issues": [],
        }, model

    try:
        graph = AuditPlan(limits)
        async with aclosing(schedule(graph, worker, budget, end)) as stream:
            async for node, pair in stream:
                key = node.id
                now = perf_counter()
                event = {"node": key, "elapsed": round((now - started) * 1000), "usage": budget.summary()}
                if pair is None:
                    operations[key] = now
                    if key in ("parse", "priority", "review"):
                        event["graph"] = graph_snapshot(graph)
                    yield {**event, "state": "running"}
                    continue
                result, model = pair
                step = {
                    **event,
                    **result,
                    "state": "done",
                    "duration": round((now - operations[key]) * 1000),
                    "engine": model.engine if model else "本机工具",
                    "notice": model.notice if model else "",
                    "tokens": model.tokens if model else 0,
                    "called": bool(model and model.called),
                }
                steps[key] = step
                if key in BRANCHES and all(k in steps for k in BRANCHES):
                    failed = [k for k in LABELS if steps[k]["issues"]]
                    graph.assess(failed)
                yield step
        # 审批资格重新读取每项必经检查。计划与模型都没有授权修改这些结果。
        issues = [issue for key in LABELS for issue in steps[key]["issues"]]
        report = {
            "kind": document["kind"],
            "digest": document["digest"],
            "sample": document["sample"],
            "fields": request.fields.model_dump(),
            "original": document["fields"],
            "conditions": request.model_dump(exclude={"document_id", "fields", "use_model"}),
            "steps": steps,
            "issues": issues,
            "summary": steps["review"]["summary"],
            "action": steps["review"]["details"][0],
            "can_approve": not issues,
            "duration": steps["review"]["elapsed"],
            "plan": graph_snapshot(graph),
            "usage": budget.summary(),
        }
        run_id = store.reports.add(report)
        yield {
            "node": "human",
            "state": "waiting",
            "run_id": run_id,
            "report": {k: v for k, v in report.items() if k != "steps"},
        }
    except AnalysisError as exc:
        yield {"node": "run", "state": "error", "summary": str(exc)}
    except (PolicyUnavailable, OSError, ValueError, IndexError, KeyError):
        yield {"node": "run", "state": "error", "summary": "模拟制度缺失或已变更，无法完成核对。"}
    except sqlite3.Error:
        yield {"node": "run", "state": "error", "summary": "本机查重失败，未生成审批结论。"}
